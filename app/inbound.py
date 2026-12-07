"""Reimbursements page (Nick, Nov 4 2026): inbound shipments with units Amazon didn't receive, grouped by shipment plan.

Refreshed daily by the Hub itself from SP-API:
- shipments   GET /fba/inbound/v0/shipments (DATE_RANGE, last ~150 days) -> status, FC, name. The plan is the name's
              timestamp ("FBA STA (08/04/2026 15:55)-MCI4"): Nick splits a plan into shipments to several FCs and
              Amazon nets units across the plan's shipments.
- items       GET /fba/inbound/v0/shipments/{id}/items -> shipped / received per SKU (one call returns everything).
- receipts    GET_LEDGER_DETAIL_VIEW_DATA (Receipts, Reference ID = shipment) -> first / last check-in, product titles.
              Closed date = last receipt (or the day the Hub first saw the shipment CLOSED).
- reimbursed  GET_FBA_REIMBURSEMENTS_DATA -> Lost_Inbound reimbursements with case IDs.
Case status comes from Amazon's case emails, read daily by Claude (the "Nightly hub refresh" task) and posted to
POST /api/engine/inbound/cases in the same shape as claude/inbound-nightly/decisions.json.

Claim window (Nick, Nov 4 2026): lost inbound is claimable up to 9 months after the shipment was delivered (first check-in;
setting reimb_window_months). Zero-received shipments have no check-in, so delivery is estimated as plan date + 30 days.

Unit cost (Nick, Dec 2 2026: "InventoryLab first"): the latest InventoryLab cost for the SKU (sku_costs, the daily
InventoryLab upload); else the average order-ledger cost for the ASIN (last 400 days); else the newest lead cost.
InventoryLab's $0.01 placeholder counts as no cost. Each SKU row says which one it used (cost_src: il / ledger / lead).
"""
from __future__ import annotations

import asyncio
import csv
import gzip
import io
import json
import logging
import re
import time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from . import db, sellable
from .leads import get_setting
from .orders import jsonable

log = logging.getLogger("ledger.inbound")
status: dict = {"last_run": None, "last_error": None, "shipments": 0}
_CT = ZoneInfo("America/Chicago")
LOOKBACK_DAYS = 330   # 9-month window + time to deliver
ACTIVE = ("SHIPPED", "IN_TRANSIT", "DELIVERED", "CHECKED_IN", "RECEIVING", "CLOSED")


def plan_of(name: str | None) -> tuple[str, date | None]:
    """'FBA STA (08/04/2026 15:55)-MCI4' -> ('08/04/2026 15:55', 2026-08-04)."""
    n = name or ""
    m = re.search(r"(\d\d)/(\d\d)/(\d{4})(?:\s+(\d\d:\d\d))?", n)
    if m:
        return f"{m.group(1)}/{m.group(2)}/{m.group(3)}" + (f" {m.group(4)}" if m.group(4) else ""), date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
    m = re.search(r"(\d{4})-(\d\d)-(\d\d)(?:\s+(\d\d:\d\d))?", n)
    if m:
        return m.group(0), date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return n.strip() or "?", None


def _add_months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    y, m = d.year + y, m + 1
    import calendar
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def _day(v) -> date | None:
    v = (v or "").strip()
    for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(v[:10], fmt).date()
        except ValueError:
            pass
    return None


async def _get(c, path, params):
    for i in range(10):   # report documents allow about one call a minute after a burst of 15
        r = await c.get(sellable.SP + path, headers={"x-amz-access-token": await sellable._token(c)}, params=params)
        if r.status_code == 429:
            await asyncio.sleep(min(60, 5 * (i + 1)))
            continue
        if r.status_code >= 400:
            raise RuntimeError(f"{path}: {r.status_code} {r.text[:200]}")
        return r.json()
    raise RuntimeError(f"{path}: rate limited")


def _ts(v) -> datetime | None:
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None


async def _download(c, doc_id: str, keep=None, seen: set | None = None) -> list[dict]:
    """Report rows. `keep(row)` returns the slimmed row to keep, or None to drop it. The file is decompressed and read
    line by line, so a big report (the inventory ledger is every sale, transfer and adjustment) never sits in memory
    whole: holding it all ran the 512 MB server out of memory (Nov 2026)."""
    d = await _get(c, f"/reports/2021-06-30/documents/{doc_id}", {})
    raw = (await c.get(d["url"])).content
    buf = gzip.GzipFile(fileobj=io.BytesIO(raw)) if d.get("compressionAlgorithm") == "GZIP" else io.BytesIO(raw)
    del raw
    out = []
    with io.TextIOWrapper(buf, encoding="utf-8", errors="replace", newline="") as f:
        for row in csv.DictReader(f, delimiter="\t"):
            if seen is not None:
                seen.add((row.get("Event Type") or "").strip())
            if keep is not None:
                row = keep(row)
                if row is None:
                    continue
            out.append(row)
    return out


async def _report(c, rtype: str, start: datetime, end: datetime | None = None, keep=None) -> list[dict]:
    # A report covering the same range made in the last 20 hours is reused (createReport has a small quota).
    since = (datetime.now(timezone.utc) - timedelta(hours=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    j = await _get(c, "/reports/2021-06-30/reports", {"reportTypes": rtype, "processingStatuses": "DONE", "createdSince": since, "pageSize": 50})
    want_end = end or datetime.now(timezone.utc)
    for x in j.get("reports", []):
        a, b = _ts(x.get("dataStartTime")), _ts(x.get("dataEndTime"))
        if a and b and a <= start + timedelta(days=1) and b >= want_end - timedelta(days=1) and x.get("reportDocumentId"):
            return await _download(c, x["reportDocumentId"], keep)
    body = {"reportType": rtype, "marketplaceIds": [sellable.MP], "dataStartTime": start.strftime("%Y-%m-%dT%H:%M:%SZ")}
    if end:
        body["dataEndTime"] = end.strftime("%Y-%m-%dT%H:%M:%SZ")
    for i in range(6):   # createReport has a small quota per report type: wait and retry
        r = await c.post(sellable.SP + "/reports/2021-06-30/reports", headers={"x-amz-access-token": await sellable._token(c)}, json=body)
        if r.status_code != 429:
            break
        await asyncio.sleep(60 * (i + 1))
    if r.status_code >= 400:
        raise RuntimeError(f"report {rtype}: {r.status_code} {r.text[:200]}")
    rid = r.json()["reportId"]
    for _ in range(120):
        await asyncio.sleep(15)
        j = await _get(c, f"/reports/2021-06-30/reports/{rid}", {})
        st = j.get("processingStatus")
        if st == "DONE":
            return await _download(c, j["reportDocumentId"], keep)
        if st in ("CANCELLED", "FATAL"):
            return []   # CANCELLED = no data in the range
    raise RuntimeError(f"report {rtype} timed out")


_LEDGER_COLS = ("Event Type", "Reference ID", "Date", "Date and Time", "MSKU", "ASIN", "FNSKU", "Title", "Quantity")


def _receipt_row(row: dict) -> dict | None:
    """Only Receipts rows (and only the columns the sync reads) are kept from the ledger."""
    if (row.get("Event Type") or "").strip() != "Receipts":
        return None
    return {k: row.get(k) for k in _LEDGER_COLS}


_DOC_TYPES: dict = {}   # ledger report document -> event types it holds (a filtered one isn't re-downloaded)


async def _ledger(c, start: datetime, now: datetime, keep=None, need: set | None = None) -> list[dict]:
    """Inventory ledger rows from start to now. Ledger reports made in the last 24 hours (by this Hub or by Claude's
    nightly run) are reused when together they cover the range; only the gaps get new 90-day reports, because
    Amazon allows very few new ledger reports per hour. `keep` slims rows (default: Receipts only).
    `need` = event types the caller reads (default: Receipts). A reused report missing any of them is skipped: some
    ledger reports are requested for one event type only (e.g. Adjustments) and the report list doesn't say so.
    Each kept dict row gets "_doc" = which report it came from, so callers can tell overlap repeats from real repeats."""
    if keep is None:
        keep, need = _receipt_row, need or {"Receipts"}
    since = (now - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
    have, p = [], {"reportTypes": "GET_LEDGER_DETAIL_VIEW_DATA", "processingStatuses": "DONE", "createdSince": since, "pageSize": 100}
    for _ in range(5):
        j = await _get(c, "/reports/2021-06-30/reports", p)
        for x in j.get("reports", []):
            a, b = _ts(x.get("dataStartTime")), _ts(x.get("dataEndTime"))
            if a and b and b - a > timedelta(days=2) and x.get("reportDocumentId"):
                have.append((a, b, x["reportDocumentId"]))
        if not j.get("nextToken"):
            break
        p = {"nextToken": j["nextToken"]}
    rows, cur, stop, n = [], start, now - timedelta(days=1), 0
    bad: set = {d for d, ts in _DOC_TYPES.items() if need and not need <= ts}

    def tag(rs):
        for r in rs:
            if isinstance(r, dict):
                r["_doc"] = n
        return rs

    for _ in range(24):
        if cur >= stop:
            break
        cands = sorted((h for h in have if h[2] not in bad and h[0] <= cur + timedelta(days=1) and h[1] > cur + timedelta(days=1)),
                       key=lambda h: -h[1].timestamp())
        got = False
        for a, b, doc in cands:
            seen: set = set()
            rs = await _download(c, doc, keep, seen)
            _DOC_TYPES[doc] = seen
            if need and not need <= seen:
                bad.add(doc)   # a report filtered to other event types
                continue
            n += 1
            rows += tag(rs)
            cur, got = b, True
            break
        if got:
            continue
        nxt = min([h[0] for h in have if h[0] > cur and h[2] not in bad] or [now])
        end = min(cur + timedelta(days=89), nxt + timedelta(days=1), now - timedelta(hours=1))
        n += 1
        rows += tag(await _report(c, "GET_LEDGER_DETAIL_VIEW_DATA", cur, end, keep))
        cur = end
    return rows


def mem_mb() -> dict:
    """This process's memory now and at its peak (MB), from /proc."""
    out = {}
    try:
        for line in open("/proc/self/status"):
            if line.startswith(("VmRSS:", "VmHWM:")):
                out["rss" if line.startswith("VmRSS") else "peak"] = round(int(line.split()[1]) / 1024)
    except OSError:
        pass
    return out


def mem_trim() -> dict:
    """Hand memory Python has freed back to the system (glibc keeps it otherwise)."""
    import gc
    gc.collect()
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass
    return mem_mb()


async def sync() -> dict:
    """Pull shipments, items, receipts and reimbursements from Amazon into the Hub."""
    if not sellable.ENABLED:
        return {"skipped": "SP-API keys not set"}
    now = datetime.now(timezone.utc)
    out = {"shipments": 0, "items_fetched": 0, "receipts": 0, "reimb": 0}
    async with httpx.AsyncClient(timeout=60) as c:
        # 1. shipments
        ships = {}
        p = {"MarketplaceId": sellable.MP, "QueryType": "DATE_RANGE",
             "LastUpdatedAfter": (now - timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ"),
             "LastUpdatedBefore": (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
             "ShipmentStatusList": ",".join(ACTIVE + ("WORKING", "CANCELLED", "DELETED", "ERROR"))}
        for _ in range(100):
            pl = (await _get(c, "/fba/inbound/v0/shipments", p)).get("payload", {})
            n0 = len(ships)
            for s in pl.get("ShipmentData", []):
                ships[s["ShipmentId"]] = s
            nt = pl.get("NextToken")
            if not nt or len(ships) == n0:
                break
            p = {"MarketplaceId": sellable.MP, "QueryType": "NEXT_TOKEN", "NextToken": nt}
            await asyncio.sleep(0.6)
        async with db.pool.connection() as conn:
            cur = await conn.execute("SELECT shipment_id, status, items_at, closed_seen_at, last_receipt FROM inbound_shipments")
            have = {r["shipment_id"]: r for r in await cur.fetchall()}
            for sid, s in ships.items():
                pk, pd = plan_of(s.get("ShipmentName"))
                st = s.get("ShipmentStatus")
                await conn.execute(
                    """INSERT INTO inbound_shipments (shipment_id, name, plan_key, plan_created, fc, status, closed_seen_at, updated_at)
                       VALUES (%s,%s,%s,%s,%s,%s, NULL, now())
                       ON CONFLICT (shipment_id) DO UPDATE SET name=EXCLUDED.name, plan_key=EXCLUDED.plan_key, plan_created=EXCLUDED.plan_created,
                         fc=EXCLUDED.fc, status=EXCLUDED.status, updated_at=now(),
                         closed_seen_at=COALESCE(inbound_shipments.closed_seen_at,
                           CASE WHEN EXCLUDED.status = 'CLOSED' AND inbound_shipments.status <> 'CLOSED' THEN now() END)""",
                    (sid, s.get("ShipmentName"), pk, pd, s.get("DestinationFulfillmentCenterId"), st))
            await conn.commit()
        out["shipments"] = len(ships)
        # 2. items: shipments still moving every day; closed ones once more after they close,
        #    and again whenever the ledger shows a receipt dated on or after the last read (Amazon finds units late)
        todo = []
        for sid, s in ships.items():
            st = s.get("ShipmentStatus")
            if st not in ACTIVE:
                continue
            h = have.get(sid)
            if not h or not h["items_at"] or st != "CLOSED" or h["status"] != "CLOSED" \
                    or (h["last_receipt"] and h["last_receipt"] >= h["items_at"].date()):
                todo.append(sid)
        for sid in todo:
            items = {}
            pp = {"MarketplaceId": sellable.MP}
            for _ in range(40):
                pl = (await _get(c, f"/fba/inbound/v0/shipments/{sid}/items", pp)).get("payload", {})
                n0 = len(items)
                for it in pl.get("ItemData", []):
                    items[it["SellerSKU"]] = it
                nt = pl.get("NextToken")
                if not nt or len(items) == n0:
                    break
                pp = {"MarketplaceId": sellable.MP, "NextToken": nt}
                await asyncio.sleep(0.6)
            async with db.pool.connection() as conn:
                async with conn.transaction():
                    await conn.execute("DELETE FROM inbound_items WHERE shipment_id=%s", (sid,))
                    for it in items.values():
                        await conn.execute(
                            "INSERT INTO inbound_items (shipment_id, sku, fnsku, shipped, received) VALUES (%s,%s,%s,%s,%s)",
                            (sid, it["SellerSKU"], it.get("FulfillmentNetworkSKU"), int(it.get("QuantityShipped") or 0), int(it.get("QuantityReceived") or 0)))
                    await conn.execute("UPDATE inbound_shipments SET items_at=now() WHERE shipment_id=%s", (sid,))
            out["items_fetched"] += 1
            await asyncio.sleep(0.6)
        # 3. receipts from the inventory ledger (90-day windows)
        rec: dict = {}
        titles: dict = {}
        by_doc: dict = {}   # (shipment, sku, day) -> {report: units}; reports overlap, so units are summed per report
        for row in await _ledger(c, now - timedelta(days=LOOKBACK_DAYS), now):
            if (row.get("Event Type") or "").strip() != "Receipts":
                continue
            sid = (row.get("Reference ID") or "").strip()
            d = _day(row.get("Date") or row.get("Date and Time"))
            if not d:
                continue
            a, b = rec.get(sid, (d, d))
            rec[sid] = (min(a, d), max(b, d))
            try:
                q = int(row.get("Quantity") or 0)
            except ValueError:
                q = 0
            if sid and row.get("MSKU"):
                g = by_doc.setdefault((sid, row["MSKU"].strip(), d), {})
                g[row.get("_doc")] = g.get(row.get("_doc"), 0) + q
            if row.get("MSKU") and row.get("ASIN"):
                titles[row["MSKU"].strip()] = (row["ASIN"].strip(), (row.get("FNSKU") or "").strip(), (row.get("Title") or "").strip()[:300])
        # 4. reimbursements
        rb = await _report(c, "GET_FBA_REIMBURSEMENTS_DATA", now - timedelta(days=LOOKBACK_DAYS + 30))
    async with db.pool.connection() as conn:
        async with conn.transaction():
            for sid, (a, b) in rec.items():
                await conn.execute("UPDATE inbound_shipments SET first_receipt=%s, last_receipt=%s WHERE shipment_id=%s", (a, b, sid))
            for (sid, sku, d), g in by_doc.items():
                await conn.execute("INSERT INTO inbound_receipts (shipment_id, sku, day, units) VALUES (%s,%s,%s,%s) "
                                   "ON CONFLICT (shipment_id, sku, day) DO UPDATE SET units=EXCLUDED.units "
                                   "WHERE inbound_receipts.units <> EXCLUDED.units", (sid, sku, d, max(g.values(), key=abs)))
            for sku, (asin, fnsku, t) in titles.items():
                await conn.execute("INSERT INTO inbound_skus (sku, asin, fnsku, title) VALUES (%s,%s,%s,%s) "
                                   "ON CONFLICT (sku) DO UPDATE SET asin=EXCLUDED.asin, fnsku=EXCLUDED.fnsku, title=COALESCE(NULLIF(EXCLUDED.title,''), inbound_skus.title)",
                                   (sku, asin, fnsku, t))
            for r in rb:
                rid, sku = (r.get("reimbursement-id") or "").strip(), (r.get("sku") or "").strip()
                if not rid:
                    continue
                def num(k):
                    try:
                        return float((r.get(k) or "0").strip() or 0)
                    except ValueError:
                        return 0.0
                await conn.execute(
                    """INSERT INTO inbound_reimb (reimbursement_id, sku, fnsku, asin, case_id, reason, approval_date, amount, qty_cash, qty_inv, title,
                         orig_id, orig_type)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (reimbursement_id, sku) DO UPDATE SET amount=EXCLUDED.amount, qty_cash=EXCLUDED.qty_cash, qty_inv=EXCLUDED.qty_inv,
                         case_id=EXCLUDED.case_id, reason=EXCLUDED.reason, orig_id=EXCLUDED.orig_id, orig_type=EXCLUDED.orig_type""",
                    (rid, sku, (r.get("fnsku") or "").strip(), (r.get("asin") or "").strip(), (r.get("case-id") or "").strip() or None,
                     (r.get("reason") or "").strip(), (r.get("approval-date") or "")[:10] or None, num("amount-total"),
                     int(num("quantity-reimbursed-cash")), int(num("quantity-reimbursed-inventory")), (r.get("product-name") or "")[:300],
                     (r.get("original-reimbursement-id") or "").strip() or None, (r.get("original-reimbursement-type") or "").strip() or None))
            await conn.execute("SELECT pg_notify('ledger', %s)", (json.dumps({"t": "inbound", "op": "sync"}),))
    out["receipts"], out["reimb"] = len(rec), len(rb)
    return out


async def loop() -> None:
    """Once a day (and at start if the last refresh is over 20 hours old)."""
    if not sellable.ENABLED:
        return
    await asyncio.sleep(120)
    while True:
        try:
            async with db.pool.connection() as conn:
                cur = await conn.execute("SELECT value FROM settings WHERE key='inbound_synced_at'")
                r = await cur.fetchone()
            last = datetime.fromisoformat(r["value"]) if r and r["value"] else None
            if not last or datetime.now(timezone.utc) - last > timedelta(hours=20):
                res = await sync()
                async with db.pool.connection() as conn:
                    await conn.execute("INSERT INTO settings (key, value) VALUES ('inbound_synced_at', %s) ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
                                       (json.dumps(datetime.now(timezone.utc).isoformat()),))
                status.update(last_run=time.strftime("%Y-%m-%d %H:%M:%S"), last_error=None, result=res)
        except Exception as e:
            status["last_error"] = str(e)[:300]
            log.exception("inbound sync failed")
        finally:
            status["rss_mb_after"] = mem_trim()
        await asyncio.sleep(1800)


async def save_cases(data: dict) -> dict:
    """Engine: {SID: {case, st: pending|decided, at, opened, reimb: [ids], deny: {fnsku: [units, note]}, rereview?, note?, link?}}
    (the decisions.json shape). Replaces each shipment's case record."""
    n = 0
    async with db.pool.connection() as conn:
        async with conn.transaction():
            for sid, v in (data or {}).items():
                if not re.fullmatch(r"FBA[0-9A-Z]{6,12}", str(sid)) or not isinstance(v, dict):
                    continue
                await conn.execute(
                    """INSERT INTO inbound_cases (shipment_id, case_id, status, opened, decided, data, updated_at)
                       VALUES (%s,%s,%s,%s,%s,%s::jsonb, now())
                       ON CONFLICT (shipment_id) DO UPDATE SET case_id=EXCLUDED.case_id, status=EXCLUDED.status, opened=EXCLUDED.opened,
                         decided=EXCLUDED.decided, data=EXCLUDED.data, updated_at=now()""",
                    (sid, str(v.get("case") or "") or None, v.get("st") or "pending", (v.get("opened") or None),
                     (v.get("at") if v.get("st") == "decided" else None), json.dumps(v)))
                n += 1
            await conn.execute("SELECT pg_notify('ledger', %s)", (json.dumps({"t": "inbound", "op": "cases"}),))
    return {"cases": n}


async def save_sc(items: list) -> dict:
    """Engine: Seller Central's discrepancy table per shipment, read from the shipment's Contents tab
    (Send to Amazon > shipment > Contents > "View discrepancies"): [{sid, msg, total, rows: [{sku, fnsku, expected, located, disc, status}]}].
    Amazon's reconciliation there (units located later, mislabels moved between SKUs) is what a lost-inbound case is judged
    on, and it differs from the API's QuantityReceived, so the page uses it whenever it has it (Nick, Nov 4 2026)."""
    n = 0
    async with db.pool.connection() as conn:
        async with conn.transaction():
            for x in items or []:
                sid = str(x.get("sid") or x.get("shipment_id") or "")
                rows = x.get("rows")
                if not re.fullmatch(r"FBA[0-9A-Z]{6,12}", sid) or not isinstance(rows, list):
                    continue
                clean = []
                for r in rows:
                    if not isinstance(r, dict) or not r.get("sku"):
                        continue
                    def num(k):
                        v = r.get(k)
                        return int(v) if isinstance(v, (int, float)) else None
                    clean.append({"sku": str(r["sku"])[:80], "fnsku": str(r.get("fnsku") or "")[:20], "expected": num("expected"),
                                  "located": num("located"), "disc": num("disc"), "status": str(r.get("status") or "")[:80]})
                total = x.get("total") if isinstance(x.get("total"), int) else None
                await conn.execute(
                    """INSERT INTO inbound_sc (shipment_id, msg, rows, total, fetched_at) VALUES (%s,%s,%s::jsonb,%s, now())
                       ON CONFLICT (shipment_id) DO UPDATE SET msg=EXCLUDED.msg, rows=EXCLUDED.rows, total=EXCLUDED.total, fetched_at=now()""",
                    (sid, str(x.get("msg") or "")[:500], json.dumps(clean), total))
                n += 1
            await conn.execute("SELECT pg_notify('ledger', %s)", (json.dumps({"t": "inbound", "op": "sc"}),))
    return {"shipments": n}


async def _since_sc(conn, scs: dict) -> dict:
    """{shipment: {sku: units}} to take off Seller Central's last-read discrepancy: units Amazon received, plus units it
    reimbursed as Lost_Inbound, after that read (Nick, Dec 6 2026: no more Seller Central reads; Claude in Chrome can't
    open it). Receipts that net negative are ignored: those are Amazon moving units between SKUs, which Seller Central's
    discrepancy doesn't follow. Tested Nov 23 -> Nov 28: 165 to 166 of 171 shipments matched Seller Central exactly."""
    out: dict = {}
    if not scs:
        return out
    cur = await conn.execute(
        """SELECT r.shipment_id, r.sku, sum(r.units) u FROM inbound_receipts r JOIN inbound_sc s USING (shipment_id)
            WHERE r.shipment_id = ANY(%s) AND r.day > (s.fetched_at AT TIME ZONE 'America/Chicago')::date
            GROUP BY 1, 2 HAVING sum(r.units) > 0""", (list(scs),))
    for r in await cur.fetchall():
        out.setdefault(r["shipment_id"], {})[r["sku"]] = int(r["u"])
    cur = await conn.execute("SELECT shipment_id, case_id, data FROM inbound_cases WHERE shipment_id = ANY(%s)", (list(scs),))
    by_rid, by_case = {}, {}
    for c in await cur.fetchall():
        for d in (c["data"] or {}, (c["data"] or {}).get("rereview") or {}):
            for rid in d.get("reimb") or []:
                by_rid[str(rid)] = c["shipment_id"]
            if d.get("case"):
                by_case[str(d["case"])] = c["shipment_id"]
        if c["case_id"]:
            by_case[c["case_id"]] = c["shipment_id"]
    cur = await conn.execute("SELECT reimbursement_id, case_id, sku, approval_date, qty_cash, qty_inv FROM inbound_reimb "
                             "WHERE reason ILIKE 'Lost_Inbound%%'")
    for r in await cur.fetchall():
        sid = by_rid.get(r["reimbursement_id"]) or by_case.get(r["case_id"] or "")
        sc = scs.get(sid) if sid else None
        if sc and r["approval_date"] and r["approval_date"] > sc["fetched_at"].astimezone(_CT).date():
            g = out.setdefault(sid, {})
            g[r["sku"]] = g.get(r["sku"], 0) + (r["qty_cash"] or 0) + (r["qty_inv"] or 0)
    return out


def _sc_rows(api_rows: list, sc: dict | None, since: dict | None = None) -> tuple[list, bool]:
    """A closed shipment's per-SKU shipped/received as Seller Central reconciles it. SC lists only the SKUs with a
    discrepancy (or every SKU with discrepancy 0), so SKUs it doesn't list count as received in full. Falls back to the
    API rows when SC wasn't read completely or still shows receiving. `since` (_since_sc) = units per SKU found or
    reimbursed after that read; they close the gap, never past shipped."""
    if not sc:
        return api_rows, False
    rows = sc.get("rows") or []
    if (not rows and sc.get("total") is None) or (sc.get("total") is not None and sc["total"] > len(rows)) \
            or any(r.get("disc") is None for r in rows):
        return api_rows, False   # (no rows with total 0 = Seller Central shows no discrepancy at all)
    by = {r["sku"]: r for r in rows}
    out = []
    for a in api_rows:
        r = by.pop(a["sku"], None)
        if r is None:
            out.append({**a, "received": a["shipped"]})
        else:
            shipped = r["expected"] if r.get("expected") is not None else a["shipped"]
            rec = r["located"] if r.get("located") is not None else shipped + r["disc"]
            out.append({**a, "shipped": shipped, "received": rec})
    for r in by.values():   # a SKU Seller Central lists that the API doesn't
        shipped = r.get("expected") or 0
        out.append({"shipment_id": None, "sku": r["sku"], "fnsku": r.get("fnsku"), "shipped": shipped,
                    "received": r["located"] if r.get("located") is not None else shipped + r["disc"]})
    for r in out:
        u = (since or {}).get(r["sku"], 0)
        if u > 0 and r["received"] < r["shipped"]:
            r["received"] = min(r["shipped"], r["received"] + u)
    return out, True


async def page(include_all: bool = False) -> dict:
    months = int(await get_setting("reimb_window_months", 9) or 9)
    chat = await get_setting("reimb_chat_url", None)
    today = datetime.now().astimezone().date()
    async with db.pool.connection() as conn:
        cur = await conn.execute(
            "SELECT * FROM inbound_shipments WHERE status = ANY(%s) AND (plan_created IS NULL OR plan_created >= current_date - %s)",
            (list(ACTIVE), LOOKBACK_DAYS + 30))
        ships = {r["shipment_id"]: dict(r) for r in await cur.fetchall()}
        cur = await conn.execute("SELECT * FROM inbound_items WHERE shipment_id = ANY(%s)", (list(ships),))
        items = await cur.fetchall()
        cur = await conn.execute("SELECT * FROM inbound_sc WHERE shipment_id = ANY(%s)", (list(ships),))
        scs = {r["shipment_id"]: dict(r) for r in await cur.fetchall()}
        since = await _since_sc(conn, scs)
        cur = await conn.execute("SELECT * FROM inbound_cases")
        cases = {r["shipment_id"]: dict(r) for r in await cur.fetchall()}
        cur = await conn.execute("SELECT * FROM inbound_reimb WHERE reason ILIKE 'Lost_Inbound%%'")
        reimb = [dict(r) for r in await cur.fetchall()]
        skus = list({i["sku"] for i in items})
        cur = await conn.execute("SELECT sku, asin, title FROM inbound_skus WHERE sku = ANY(%s)", (skus,))
        info = {r["sku"]: r for r in await cur.fetchall()}
        sku_asin = {k: v["asin"] for k, v in info.items() if v["asin"]}
        titles = {k: v["title"] for k, v in info.items() if v["title"]}
        for r in reimb:   # reimbursements also name the SKU's ASIN
            if r["sku"] and r["asin"]:
                sku_asin.setdefault(r["sku"], r["asin"])
                if r.get("title"):
                    titles.setdefault(r["sku"], r["title"])
        asins = list(set(sku_asin.values()))
        cur = await conn.execute(
            """SELECT upper(btrim(i.asin)) asin, avg(i.cost_per_unit) c FROM order_items i JOIN orders o ON o.id=i.order_id
                WHERE upper(btrim(i.asin)) = ANY(%s) AND i.cost_per_unit > 0 AND o.order_date > current_date - 400 GROUP BY 1""", (asins,))
        cost = {r["asin"]: float(r["c"]) for r in await cur.fetchall()}
        ledger_set = set(cost)
        cur = await conn.execute(
            """SELECT DISTINCT ON (upper(btrim(asin))) upper(btrim(asin)) asin, cost FROM leads
                WHERE upper(btrim(asin)) = ANY(%s) AND cost > 0 ORDER BY upper(btrim(asin)), lead_date DESC""", (asins,))
        lead_c = {r["asin"]: float(r["cost"]) for r in await cur.fetchall()}
        cur = await conn.execute(   # InventoryLab first (Nick, Dec 2 2026); $0.01 is InventoryLab's placeholder
            """SELECT DISTINCT ON (sku) sku, cost FROM sku_costs WHERE sku = ANY(%s) AND cost > 0.01
                ORDER BY sku, as_of DESC""", (list(set(skus) | {r["sku"] for r in reimb if r["sku"]}),))
        il_c = {r["sku"]: float(r["cost"]) for r in await cur.fetchall()}
    for a, c in lead_c.items():
        cost.setdefault(a, c)

    def unit_cost(sku, asin=None):
        """(cost, source) for one unit: InventoryLab by SKU, else ledger average, else lead cost, by ASIN."""
        if sku and sku in il_c:
            return il_c[sku], "il"
        a = (asin or sku_asin.get(sku or "") or "").strip().upper()
        if a in cost:
            return cost[a], ("ledger" if a in ledger_set else "lead")
        return None, None
    fn_sku = {i["fnsku"]: i["sku"] for i in items if i.get("fnsku")}
    fn_asin = {i["fnsku"]: sku_asin[i["sku"]] for i in items if i.get("fnsku") and i["sku"] in sku_asin}
    by_ship: dict = {}
    for i in items:
        by_ship.setdefault(i["shipment_id"], []).append(i)
    rb_by_id: dict = {}
    for r in reimb:
        rb_by_id.setdefault(r["reimbursement_id"], []).append(r)
        if r["case_id"]:
            rb_by_id.setdefault("case:" + r["case_id"], []).append(r)
    plans: dict = {}
    for sid, s in ships.items():
        plans.setdefault(s["plan_key"], []).append(s)
    out = []
    for pk, ss in plans.items():
        agg: dict = {}
        shp = []
        for s in sorted(ss, key=lambda x: x["shipment_id"]):
            sid = s["shipment_id"]
            rows = by_ship.get(sid, [])
            sc = scs.get(sid)
            use_sc = False
            if s["status"] == "CLOSED":
                rows, use_sc = _sc_rows(rows, sc, since.get(sid))
            shipped, received = sum(r["shipped"] for r in rows), sum(r["received"] for r in rows)
            short = sum(max(0, r["shipped"] - r["received"]) for r in rows)
            closed = None
            if s["status"] == "CLOSED":
                closed = s["last_receipt"] or (s["closed_seen_at"].date() if s["closed_seen_at"] else None)
            delivered, est = s["first_receipt"], False
            if not delivered and s["status"] in ("CLOSED", "RECEIVING", "CHECKED_IN", "DELIVERED") and s["plan_created"]:
                delivered, est = s["plan_created"] + timedelta(days=30), True   # nothing checked in: estimate
            deadline = _add_months(delivered, months) if delivered else None
            cs = cases.get(sid)
            cdata = (cs or {}).get("data") or {}
            ids = list(cdata.get("reimb") or [])
            if cdata.get("rereview"):
                ids += list(cdata["rereview"].get("reimb") or [])
            paid_rows = []
            seen = set()
            for k in ids + (["case:" + cs["case_id"]] if cs and cs.get("case_id") else []):
                for r in rb_by_id.get(k, []):
                    key = (r["reimbursement_id"], r["sku"])
                    if key not in seen:
                        seen.add(key)
                        paid_rows.append(r)
            dn = [(k, int(v[0])) for k, v in (cdata.get("deny") or {}).items() if isinstance(v, list) and v]
            denied = sum(u for _, u in dn)
            denied_v = sum(u * (unit_cost(fn_sku.get(k), fn_asin.get(k))[0] or 0) for k, u in dn)   # at your unit cost
            case = None
            if cs:
                case = {"id": cs["case_id"], "status": cs["status"], "opened": cs["opened"], "decided": cs["decided"],
                        "paid": round(sum(float(r["amount"] or 0) for r in paid_rows), 2),
                        "paid_units": sum((r["qty_cash"] or 0) + (r["qty_inv"] or 0) for r in paid_rows),
                        "paid_cost": round(sum(((r["qty_cash"] or 0) + (r["qty_inv"] or 0)) * (unit_cost(r["sku"], r["asin"])[0] or 0)
                                               for r in paid_rows), 2),   # the same units at your unit cost
                        "denied_units": denied, "denied_value": round(denied_v, 2), "rereview": (cdata.get("rereview") or {}).get("case"),
                        "deny": [{"fnsku": k, "units": v[0], "note": v[1] if len(v) > 1 else ""} for k, v in (cdata.get("deny") or {}).items()]}
            sc_msg = (sc or {}).get("msg") or ""
            sc_expired = "no longer eligible" in sc_msg.lower() or "NINE_MONTH" in sc_msg
            if sc_expired and deadline and deadline >= today:
                deadline = today - timedelta(days=1)   # Seller Central says the window has closed
            m = re.search(r"case ID (\d{8,})", sc_msg)
            if m and not case:   # a case Seller Central knows about that the email check hasn't picked up yet
                case = {"id": m.group(1), "status": "pending", "opened": None, "decided": None, "paid": 0, "paid_units": 0,
                        "denied_units": 0, "rereview": None, "deny": [], "from_sc": True}
            shp.append({"id": sid, "fc": s["fc"], "status": s["status"], "shipped": shipped, "received": received, "short": short,
                        "source": "seller_central" if use_sc else "api", "sc_msg": sc_msg[:300] or None,
                        "sc_at": (sc or {}).get("fetched_at"), "sc_since": sum((since.get(sid) or {}).values()) if use_sc else 0,
                        "delivered": delivered, "delivered_est": est, "closed": closed, "deadline": deadline,
                        "days_left": (deadline - today).days if deadline else None, "case": case})
            for r in rows:
                g = agg.setdefault(r["sku"], {"sku": r["sku"], "fnsku": r["fnsku"], "shipped": 0, "received": 0, "by": {}})
                g["shipped"] += r["shipped"]
                g["received"] += r["received"]
                g["by"][sid] = [r["shipped"], r["received"]]
        paid_by_sku: dict = {}
        for s in ss:
            cs = cases.get(s["shipment_id"])
            if not cs:
                continue
            cdata = cs.get("data") or {}
            for k in list(cdata.get("reimb") or []) + (["case:" + cs["case_id"]] if cs.get("case_id") else []):
                for r in rb_by_id.get(k, []):
                    paid_by_sku[(r["sku"], r["reimbursement_id"])] = (r["sku"], (r["qty_cash"] or 0) + (r["qty_inv"] or 0))
        paid_units_sku: dict = {}
        for sku, q in paid_by_sku.values():
            paid_units_sku[sku] = paid_units_sku.get(sku, 0) + q
        sku_rows = []
        missing = missing_v = extra = 0
        for g in agg.values():
            miss = max(0, g["shipped"] - g["received"])
            ex = max(0, g["received"] - g["shipped"])
            asin = sku_asin.get(g["sku"])
            c, c_src = unit_cost(g["sku"], asin)
            missing += miss
            extra += ex
            missing_v += miss * (c or 0)
            if miss or ex:
                sku_rows.append({"sku": g["sku"], "fnsku": g["fnsku"], "asin": asin, "title": titles.get(g["sku"]),
                                 "shipped": g["shipped"], "received": g["received"], "missing": miss, "extra": ex, "cost": c, "cost_src": c_src,
                                 "paid_units": paid_units_sku.get(g["sku"], 0), "by": g["by"]})
        sku_rows.sort(key=lambda r: (-(r["missing"] * (r["cost"] or 0)), -r["missing"]))
        all_closed = all(s["status"] == "CLOSED" for s in shp)
        unfiled = [s for s in shp if not s["case"] and s["short"] > 0]
        open_deadlines = [s["deadline"] for s in unfiled if s["status"] == "CLOSED" and s["deadline"] and s["deadline"] >= today]
        pending = [s for s in shp if s["case"] and s["case"]["status"] != "decided"]
        decided = [s for s in shp if s["case"] and s["case"]["status"] == "decided"]
        if missing == 0 and not any(s["case"] for s in shp):
            continue
        if pending:
            state = "case_open"
        elif not all_closed and (unfiled or missing):   # Nick, Nov 4 2026: ready to file only once every shipment in the plan is closed
            state = "receiving"
        elif open_deadlines:
            state = "eligible"
        elif decided and not unfiled:
            state = "decided"
        elif unfiled and not open_deadlines:
            state = "expired" if all_closed else "receiving"
        else:
            state = "decided" if decided else "none"
        out.append({
            "plan": pk, "created": ss[0]["plan_created"], "shipments": shp, "shipped": sum(s["shipped"] for s in shp),
            "received": sum(s["received"] for s in shp), "missing": missing, "missing_value": round(missing_v, 2), "extra": extra,
            "paid": round(sum((s["case"] or {}).get("paid", 0) for s in shp), 2),
            "paid_units": sum((s["case"] or {}).get("paid_units", 0) for s in shp),
            "denied_units": sum((s["case"] or {}).get("denied_units", 0) for s in shp),
            "paid_cost": round(sum((s["case"] or {}).get("paid_cost", 0) for s in shp), 2),
            "denied_value": round(sum((s["case"] or {}).get("denied_value", 0) for s in shp), 2),
            "deadline": min(open_deadlines) if open_deadlines else None,
            "days_left": (min(open_deadlines) - today).days if open_deadlines else None,
            "state": state, "skus": sku_rows, "unfiled": len(unfiled),
            "to_file": sum(1 for x in unfiled if x["deadline"] and x["deadline"] >= today) if all_closed else 0,
            "all_closed": all_closed, "not_closed": sum(1 for x in shp if x["status"] != "CLOSED")})
    def _plan_dt(p):   # Nick, Nov 4 2026: plans sorted oldest to newest (plan key is "MM/DD/YYYY HH:MM")
        try:
            return datetime.strptime(p["plan"][:16], "%m/%d/%Y %H:%M")
        except (TypeError, ValueError):
            c = p.get("created")
            return c.replace(tzinfo=None) if isinstance(c, datetime) else datetime(2100, 1, 1)
    out.sort(key=lambda p: (_plan_dt(p), p["plan"]))
    if not include_all:
        out = [p for p in out if p["state"] in ("eligible", "case_open", "receiving")]
    async with db.pool.connection() as conn:
        cur = await conn.execute("SELECT value FROM settings WHERE key='inbound_synced_at'")
        r = await cur.fetchone()
    return jsonable({"plans": out, "chat": chat, "window_months": months, "synced_at": r["value"] if r else None,
                     "status": {k: v for k, v in status.items() if k != "result"}})

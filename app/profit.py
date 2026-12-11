"""Profit page (Nick, Nov 8 2026): Amazon P&L that updates through the day instead of waiting for the bookkeeper's close.

Amazon side
- Source: SP-API Finances v0 listFinancialEvents, the same posted transactions Link My Books books into QuickBooks.
  September 2026 rebuilt this way tied to QuickBooks to the cent on every Amazon.com line.
- Days are Pacific calendar days of the posting date (Amazon's marketplace time). Each day is pulled as its own
  PostedAfter/PostedBefore window, so fee events that carry no date (storage, removal, inbound) land on the window's day.
- The Hub keeps per-day totals by currency, P&L line and charge type (fin_agg) and units shipped / refunded per SKU
  (fin_units). Re-pulling a day replaces it, so late postings are picked up by the rolling refresh.
- Refresh: the last 3 days every 3 hours, the last 14 days once a day, and history back to profit_start (default
  2026-01-01), newest day first, until every day is loaded.
- Mexico (MXN) and Canada (CAD) amounts are converted to USD with that day's ECB rate (frankfurter.dev).

Product cost
- Not in Amazon's data. COGS = units shipped × unit cost for that SKU on that day, from sku_costs: InventoryLab's
  active cost per unit (FBA Inventory export, uploaded by the daily InventoryLab task) or InventoryLab's monthly SKU
  costs for older months. A sale uses the latest cost dated on or before its day, else the earliest one after.
  SKUs InventoryLab has no cost for fall back to the order ledger's average cost for the ASIN; anything left is
  counted as uncosted units on the page.
- COGS is charged on units shipped. Customer returns Amazon puts back in sellable stock credit their cost back on the
  return day ("Restocked customer returns", from the inventory ledger; Nick, Nov 8 2026). Link My Books and so
  QuickBooks don't make this credit.
- Inventory written off (Nick, Nov 8 2026): units Amazon lost or damaged in its warehouses, from the inventory ledger
  (GET_LEDGER_DETAIL_VIEW_DATA, Adjustments), at the same unit cost, on the ledger date. Lost = reason M on sellable
  stock, less units found again (F); damaged = units moved into the WAREHOUSE_DAMAGED disposition (P); plus
  unrecoverable (5); plus units Amazon destroyed (disposal orders, e.g. recalls), from the removal order report,
  on the order's last update. Missing inbound is NOT written off (Nick isn't sure those units were really missing). The
  reimbursements for these units are income on the day Amazon pays them, so a loss and its reimbursement can fall
  in different months.
"""
from __future__ import annotations

import asyncio
import json
import re
import logging
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from . import bank, db, sellable

log = logging.getLogger("ledger.profit")
PT = ZoneInfo("America/Los_Angeles")
SP = sellable.SP
status: dict = {"last_pull": None, "last_error": None, "pulled_days": 0, "phase": None, "throttled": 0, "last_day": None}
_lock = asyncio.Lock()

# ---------------------------------------------------------------- mapping SP-API amounts to P&L lines
MAP = {
    "Commission": "Referral fees", "FixedClosingFee": "Referral fees", "VariableClosingFee": "Referral fees",
    "DigitalServicesFee": "Referral fees", "SalesTaxCollectionFee": "Referral fees",
    "RefundCommission": "Refund administration fee",
    "FBAPerUnitFulfillmentFee": "FBA fulfillment fees", "FBAPerOrderFulfillmentFee": "FBA fulfillment fees",
    "FBAWeightBasedFee": "FBA fulfillment fees", "RemoteFulfillmentCredit": "FBA fulfillment fees",
    "ShippingChargeback": "Shipping & gift wrap chargebacks", "GiftwrapChargeback": "Shipping & gift wrap chargebacks",
    "FBAStorageFee": "Storage fees", "FBALongTermStorageFee": "Storage fees", "StorageRenewalBilling": "Storage fees",
    "FBAStorageUtilizationSurcharge": "Storage fees", "FBAInventoryStorageUtilizationSurcharge": "Storage fees",
    "FBARemovalFee": "Removal & disposal fees", "FBADisposalFee": "Removal & disposal fees",
    "FBAInboundConvenienceFee": "Inbound placement fees", "FBAInboundPlacementServiceFee": "Inbound placement fees",
    "FBAInboundDefectFee": "Inbound placement fees", "FBALowInventoryLevelFee": "Storage fees",
    "FBAInboundTransportationFee": "Inbound shipping", "FBAInboundTransportationProgramFee": "Inbound shipping",
    "CustomerReturnHRRUnitFee": "Returns processing fees", "FBACustomerReturnPerUnitFee": "Returns processing fees",
    "Subscription": "Subscription fees",
    "RestockingFee": "Restocking fees", "ReturnShipping": "Refunds",
    "ShippingCharge": "Shipping credits", "GiftWrap": "Gift wrap credits", "ExportCharge": "Sales",
    "PromotionMetaDataDefinitionValue": "Promotions",
}
TAX_PREFIX = ("Tax", "ShippingTax", "GiftWrapTax", "MarketplaceFacilitator", "Combined TCS", "BaseTax", "LowValueGoods")
REIMB = {"WAREHOUSE_DAMAGE", "WAREHOUSE_LOST", "WAREHOUSE_LOST_MANUAL", "REVERSAL_REIMBURSEMENT", "FREE_REPLACEMENT_REFUND_ITEMS",
         "COMPENSATED_CLAWBACK", "MISSING_FROM_INBOUND", "MISSING_FROM_INBOUND_CLAWBACK", "INBOUND_CARRIER_DAMAGE", "CS_ERROR_ITEMS",
         "WAREHOUSE_DAMAGE_EXCEPTION", "REMOVAL_ORDER_LOST", "REMOVAL_ORDER_DAMAGED", "DESTROY_REIMBURSEMENT",
         "FBA_INVENTORY_REIMBURSEMENT", "INCORRECT_FEES_ITEMS", "CUSTOMER_RETURN_DAMAGED", "RE_EVALUATION", "DISPOSAL_ERROR"}

# How the page groups the lines (QuickBooks / Link My Books account names), in order.
GROUPS = [
    ("income", "Amazon Sales", ["Sales", "Gift wrap credits"]),
    ("income", "Amazon Refunds", ["Refunds", "Restocking fees"]),
    ("income", "Amazon Shipping Income", ["Shipping credits"]),
    ("income", "Amazon Discounts & Promotions", ["Promotions"]),
    ("income", "Amazon FBA Inventory Reimbursement", ["Inventory reimbursements"]),
    ("income", "Other Amazon adjustments", ["Other adjustments"]),
    ("cogs", "Product cost", ["COGS", "Restocked customer returns"]),
    ("cogs", "Inventory written off", ["Lost in warehouse (net of found)", "Damaged in warehouse", "Unrecoverable", "Destroyed by Amazon",
                                      "Missing inbound"]),
    ("cogs", "Amazon Inbound Shipping", ["Inbound shipping"]),
    ("cogs", "Prep", ["Prep center bills"]),
    ("expense", "Amazon Seller Fees & Charges", ["Referral fees", "Refund administration fee"]),
    ("expense", "Amazon FBA Warehousing & Fulfillment", ["FBA fulfillment fees", "Shipping & gift wrap chargebacks",
                                                         "Removal & disposal fees", "Returns processing fees"]),
    ("expense", "Amazon Storage Fees", ["Storage fees", "Inbound placement fees"]),
    ("expense", "Amazon Subscription Fees", ["Subscription fees"]),
    ("expense", "Amazon Advertising", ["Advertising"]),
    ("expense", "Other Amazon fees", ["Other fees"]),
    ("opex", "Contractors", ["Ariane Armada (Wise)", "Leen Rodriguez (ACH)"]),
    ("opex", "Software & apps", ["Software & apps"]),
    ("opex", "Business insurance", ["Business insurance"]),
    ("opex", "Shipping & postage", ["Shipping & postage"]),
    ("opex", "Accounting & legal", ["Accounting (Tall Oak)", "Registered agent"]),
    ("opex", "Memberships", ["Memberships"]),
    ("opex", "Bank & card fees", ["Bank & card fees"]),
    ("other", "Cash back", ["Chase cash back", "Amex cash back"]),
    ("other", "Loan interest", ["SBA loan interest (Huntington)", "SBA loan late charges", "Auto loan interest (Chase)"]),
]
# Other income kinds a daily task loads from QuickBooks (profit_other.kind -> page line).
# Bank-side lines that count as cost of goods sold (the rest of bank.RECURRING is business expenses).
COGS_BANK_LINES = {"Prep center bills"}
OTHER_LINES = {"chase_cashback": "Chase cash back", "amex_cashback": "Amex cash back", "sba_interest": "SBA loan interest (Huntington)", "auto_interest": "Auto loan interest (Chase)", "sba_late": "SBA loan late charges"}
CASHBACK_KINDS = ("chase_cashback", "amex_cashback")
# Loan interest (Nick, Nov 8 2026) comes from the loan statements in Dropbox, posted with source "loan_statements":
# Huntington SBA loan …2470 = interest paid, from the change in each invoice's "Paid Year to Date", on the invoice date
# (plus each new late charge an invoice bills); Chase auto loan …5008 = the
# interest part of each payment, on the payment date (as QuickBooks books Chase Auto Loan Interest).


def line_for(ev: str, kind: str, label: str, reason: str) -> str | None:
    """P&L line for one amount; None = not P&L (pass-through tax, duplicate ad fields, balance recovery)."""
    leaf = label.split("|")[-1] if label else ""
    if ev == "DebtRecoveryEventList":
        return None
    if ev == "ProductAdsPaymentEventList":
        return "Advertising" if kind == "transactionValue" else None
    if ev == "RetrochargeEventList" or kind in ("BaseTax", "ShippingTax") or any(leaf.startswith(p) or label.startswith(p) for p in TAX_PREFIX):
        return None   # sales tax Amazon collects and remits
    if ev == "AdjustmentEventList":
        if reason in REIMB or "REIMBURSEMENT" in reason or "CLAWBACK" in reason:
            return "Inventory reimbursements"
        return "Other adjustments"
    if leaf == "Principal":
        return "Sales" if ev == "ShipmentEventList" else "Refunds"
    if leaf in MAP:
        return MAP[leaf]
    if ev in ("ShipmentEventList", "RefundEventList") and "Charge" in kind:
        return "Other adjustments"
    return "Other fees"


def _money(d) -> bool:
    return isinstance(d, dict) and "CurrencyAmount" in d


def _walk(obj, path, label, out):
    if _money(obj):
        out.append(("/".join(path), label, float(obj["CurrencyAmount"] or 0), obj.get("CurrencyCode") or "USD"))
        return
    if isinstance(obj, dict):
        lab = label
        for k in ("ChargeType", "FeeType", "PromotionType", "AdjustmentType", "TaxCollectionModel"):
            if isinstance(obj.get(k), str):
                lab = (label + "|" if label else "") + obj[k]
        for k, v in obj.items():
            if isinstance(v, (dict, list)):
                _walk(v, path + [k], lab, out)
    elif isinstance(obj, list):
        for x in obj:
            _walk(x, path, label, out)


def flatten(pages: list[dict]):
    """-> (agg {(cur, line, detail): amount}, units {(mp, sku): [shipped, refunded]}, n_events)"""
    agg: dict = {}
    units: dict = {}
    n = 0

    def add(cur, ln, detail, a):
        if ln is None or not a:
            return
        k = (cur, ln, detail[:80])
        agg[k] = agg.get(k, 0.0) + a

    for fe in pages:
        for ev, lst in (fe or {}).items():
            for e in lst or []:
                n += 1
                reason = e.get("FeeReason") or e.get("RetrochargeEventType") or e.get("AdjustmentType") or ""
                mp = e.get("MarketplaceName") or ""
                items = e.get("ShipmentItemList") or e.get("ShipmentItemAdjustmentList")
                if ev == "AdjustmentEventList":
                    amt = e.get("AdjustmentAmount") or {}
                    if _money(amt):
                        add(amt.get("CurrencyCode") or "USD", line_for(ev, "AdjustmentAmount", reason, reason), reason, float(amt["CurrencyAmount"] or 0))
                    continue
                if items:
                    for it in items:
                        rows: list = []
                        _walk(it, [], "", rows)
                        for kind, lab, a, cur in rows:
                            leaf = lab.split("|")[-1] if lab else kind
                            add(cur, line_for(ev, kind, lab, reason), ev.replace("EventList", "") + " · " + leaf, a)
                        q = int(it.get("QuantityShipped") or 0)
                        if q and it.get("SellerSKU"):
                            u = units.setdefault((mp, it["SellerSKU"]), [0, 0])
                            u[0 if ev == "ShipmentEventList" else 1] += q
                    rest = {k: v for k, v in e.items() if k not in ("ShipmentItemList", "ShipmentItemAdjustmentList")}
                else:
                    rest = e
                rows = []
                _walk(rest, [], "", rows)
                for kind, lab, a, cur in rows:
                    leaf = lab.split("|")[-1] if lab else kind
                    add(cur, line_for(ev, kind, lab, reason), ev.replace("EventList", "") + " · " + leaf, a)
    return agg, units, n


# ---------------------------------------------------------------- SP-API pull
def window(day: date) -> tuple[str, str]:
    a = datetime(day.year, day.month, day.day, tzinfo=PT)
    b = a + timedelta(days=1)
    cap = datetime.now(timezone.utc) - timedelta(minutes=3)
    b = min(b.astimezone(timezone.utc), cap)
    z = lambda t: t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return z(a), z(b)


async def _get(c: httpx.AsyncClient, params: dict) -> dict:
    for attempt in range(8):
        r = await c.get(SP + "/finances/v0/financialEvents", params=params,
                        headers={"x-amz-access-token": await sellable._token(c)})
        if r.status_code == 429 or r.status_code >= 500:
            status["throttled"] += 1
            await asyncio.sleep(min(60, 4 * (attempt + 1)))
            continue
        if r.status_code != 200:
            raise RuntimeError(f"financialEvents {r.status_code}: {r.text[:200]}")
        return r.json().get("payload") or {}
    raise RuntimeError("financialEvents: too many retries")


async def pull_day(day: date) -> dict:
    a, b = window(day)
    if a >= b:
        return {"day": day.isoformat(), "skipped": True}
    t0 = time.monotonic()
    pages = []
    async with httpx.AsyncClient(timeout=60) as c:
        params = {"PostedAfter": a, "PostedBefore": b, "MaxResultsPerPage": 100}
        while True:
            p = await _get(c, params)
            pages.append(p.get("FinancialEvents") or {})
            nt = p.get("NextToken")
            if not nt:
                break
            params = {"NextToken": nt}
            await asyncio.sleep(2.1)
    agg, units, n = flatten(pages)
    complete = datetime.now(timezone.utc) > datetime(day.year, day.month, day.day, tzinfo=PT) + timedelta(days=1, hours=1)
    async with db.pool.connection() as conn:
        async with conn.transaction():
            await conn.execute("DELETE FROM fin_agg WHERE day=%s", (day,))
            await conn.execute("DELETE FROM fin_units WHERE day=%s", (day,))
            if agg:
                async with conn.cursor() as cur:
                    await cur.executemany("INSERT INTO fin_agg (day, currency, line, detail, amount) VALUES (%s,%s,%s,%s,%s)",
                                          [(day, k[0], k[1], k[2], round(v, 2)) for k, v in agg.items() if round(v, 2)])
            if units:
                async with conn.cursor() as cur:
                    await cur.executemany("INSERT INTO fin_units (day, marketplace, sku, shipped, refunded) VALUES (%s,%s,%s,%s,%s)",
                                          [(day, k[0], k[1], v[0], v[1]) for k, v in units.items()])
            await conn.execute(
                """INSERT INTO fin_days (day, pulled_at, pages, events, complete) VALUES (%s, now(), %s, %s, %s)
                   ON CONFLICT (day) DO UPDATE SET pulled_at=now(), pages=EXCLUDED.pages, events=EXCLUDED.events, complete=EXCLUDED.complete""",
                (day, len(pages), n, complete))
    status["pulled_days"] += 1
    status["last_day"] = {"day": day.isoformat(), "pages": len(pages), "events": n, "secs": round(time.monotonic() - t0, 1)}
    return status["last_day"]


async def fx_refresh(start: date, end: date) -> int:
    """ECB daily rates (frankfurter.dev) for MXN and CAD -> USD per unit."""
    n = 0
    async with httpx.AsyncClient(timeout=30) as c:
        for cur in ("MXN", "CAD"):
            r = await c.get(f"https://api.frankfurter.dev/v1/{start.isoformat()}..{end.isoformat()}", params={"from": cur, "to": "USD"})
            if r.status_code != 200:
                continue
            rates = (r.json() or {}).get("rates") or {}
            async with db.pool.connection() as conn:
                async with conn.cursor() as cu:
                    await cu.executemany(
                        "INSERT INTO fx_rates (day, currency, usd) VALUES (%s,%s,%s) ON CONFLICT (day, currency) DO UPDATE SET usd=EXCLUDED.usd",
                        [(date.fromisoformat(d), cur, v.get("USD")) for d, v in rates.items() if v.get("USD")])
            n += len(rates)
    return n


async def _setting(key: str, default=None):
    async with db.pool.connection() as conn:
        r = await (await conn.execute("SELECT value FROM settings WHERE key=%s", (key,))).fetchone()
    return r["value"] if r else default


async def _set(key: str, value) -> None:
    async with db.pool.connection() as conn:
        await conn.execute("INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
                           (key, json.dumps(value)))


def today_pt() -> date:
    return datetime.now(PT).date()


async def missing_days(limit: int) -> list[date]:
    start = date.fromisoformat(await _setting("profit_start", "2026-01-01"))
    async with db.pool.connection() as conn:
        rows = await (await conn.execute(
            """SELECT d::date AS day FROM generate_series(%s::date, %s::date, interval '1 day') d
               LEFT JOIN fin_days f ON f.day = d::date WHERE f.day IS NULL ORDER BY d DESC LIMIT %s""",
            (start, today_pt(), limit))).fetchall()
    return [r["day"] for r in rows]


def _due(stamp, hours: float) -> bool:
    if not stamp:
        return True
    return datetime.now(timezone.utc) - datetime.fromisoformat(stamp) > timedelta(hours=hours)


WO_KIND = {"lost": "Lost in warehouse (net of found)", "damaged": "Damaged in warehouse", "unrecoverable": "Unrecoverable",
           "disposed": "Destroyed by Amazon", "destroyed": "Destroyed by Amazon", "inbound": "Missing inbound",
           "returned": "Restocked customer returns"}


def lost_units(missing: int, paid: int, api_short: int) -> int:
    """Units of one SKU a plan really lost. `missing` is what Seller Central still shows missing, `paid` what Amazon has
    reimbursed, `api_short` shipped − received by the API, which a payment doesn't change. Seller Central usually stops
    counting a unit as missing once it's paid for, so paid units are added back, but only up to the API shortage (some
    are still in `missing`), and never fewer than were paid for (Nick, Dec 11 2026)."""
    return max(missing, paid, min(missing + paid, api_short))


def paid_by_plan(rows: list, case_plan: dict) -> dict:
    """{(plan_key, sku): units Amazon paid cash for, net of clawbacks} from the Lost_Inbound payments and their reversals.
    A reversal has no case ID, so it follows the payment it takes back. Payments of cases with no plan on file are left out."""
    plan = {r["reimbursement_id"]: case_plan.get(str(r["case_id"] or "")) for r in rows if r["reason"] == "Lost_Inbound"}
    out: dict = defaultdict(int)
    for r in rows:
        p = plan.get(r["reimbursement_id"] if r["reason"] == "Lost_Inbound" else r["orig_id"])
        if p:
            out[(p, r["sku"])] += int(r["qty_cash"] or 0)
    return dict(out)


async def missing_inbound(a: date, b: date, by_sent: bool = False) -> list[tuple]:
    """Units missing from inbound shipment plans whose shipments are all closed, dated the day the plan's last shipment
    closed: [(day, sku, units)]. Same numbers as the Reimbursements page: per SKU across the plan (Amazon nets a plan's
    shipments), Seller Central's expected vs located for closed shipments when the Hub has it, else the API's
    shipped vs received, plus the units Amazon reimbursed (see lost_units): the payments are income on the Profit page, so
    leaving out those units' cost overstated profit (Nick, Dec 11 2026). Optional on the Profit page (Nick, Nov 8 2026:
    some of it may be prep-center mistakes).
    by_sent: date a plan's loss by the day the plan was created instead (Recovery section; Nick, Dec 11 2026: late check-ins
    put losses months after the units were sent)."""
    from . import inbound
    async with db.pool.connection() as conn:
        ships = {r["shipment_id"]: dict(r) for r in await (await conn.execute(
            "SELECT * FROM inbound_shipments WHERE status = ANY(%s)", (list(inbound.ACTIVE),))).fetchall()}
        items = await (await conn.execute("SELECT * FROM inbound_items WHERE shipment_id = ANY(%s)", (list(ships),))).fetchall()
        scs = {r["shipment_id"]: dict(r) for r in await (await conn.execute(
            "SELECT * FROM inbound_sc WHERE shipment_id = ANY(%s)", (list(ships),))).fetchall()}
        cases = await (await conn.execute("SELECT shipment_id, data FROM inbound_cases")).fetchall()
        paid_rows = await (await conn.execute(
            """SELECT reimbursement_id, sku, case_id, reason, qty_cash, orig_id FROM inbound_reimb
               WHERE reason = 'Lost_Inbound' OR (reason = 'Reimbursement_Reversal' AND orig_type = 'Lost_Inbound')""")).fetchall()
    case_plan: dict = {}
    for c in cases:
        d = c["data"] or {}
        rr = d.get("rereview")
        for cid in (d.get("case"), rr.get("case") if isinstance(rr, dict) else None):
            if cid and c["shipment_id"] in ships:
                case_plan[str(cid)] = ships[c["shipment_id"]]["plan_key"]
    paid = paid_by_plan(paid_rows, case_plan)
    by_ship: dict = {}
    for i in items:
        by_ship.setdefault(i["shipment_id"], []).append(dict(i))
    plans: dict = {}
    for sid, sh in ships.items():
        plans.setdefault(sh["plan_key"], []).append(sh)
    out = []
    for plan_key, ss in plans.items():
        if any(sh["status"] != "CLOSED" for sh in ss):
            continue
        closed = [sh["last_receipt"] or (sh["closed_seen_at"].date() if sh["closed_seen_at"] else None) for sh in ss]
        known = [c for c in closed if c]   # a shipment Amazon never checked in has no date: the others date the plan
        if not known:
            continue
        day = min(sh["plan_created"] for sh in ss if sh["plan_created"]) if by_sent and any(sh["plan_created"] for sh in ss) else max(known)
        if not (a <= day <= b):
            continue
        agg: dict = {}
        api: dict = {}
        for sh in ss:
            for r in by_ship.get(sh["shipment_id"], []):
                api[r["sku"]] = api.get(r["sku"], 0) + r["shipped"] - r["received"]
            rows, _ = inbound._sc_rows(by_ship.get(sh["shipment_id"], []), scs.get(sh["shipment_id"]))
            for r in rows:
                g = agg.setdefault(r["sku"], [0, 0])
                g[0] += r["shipped"]
                g[1] += r["received"]
        for sku in [*agg, *(s for p, s in paid if p == plan_key and s not in agg)]:
            shipped, received = agg.get(sku, (0, 0))
            lost = lost_units(max(0, shipped - received), max(0, paid.get((plan_key, sku), 0)), max(0, api.get(sku, 0)))
            if lost:
                out.append((day, sku, lost))
    return out


def _adj_row(row: dict) -> dict | None:
    """Inventory ledger rows that move cost: warehouse losses (Adjustments; units > 0 = written off, < 0 = found again)
    and customer returns Amazon put back in sellable stock (CustomerReturns, SELLABLE; units < 0 = cost credited back,
    Nick, Nov 8 2026: the unit is inventory again and its cost was charged at the first sale, so without the credit
    it would be charged twice when it resells)."""
    ev = (row.get("Event Type") or "").strip()
    if ev not in ("Adjustments", "CustomerReturns"):
        return None
    rs, disp = (row.get("Reason") or "").strip(), (row.get("Disposition") or "").strip()
    try:
        q = int(row.get("Quantity") or 0)
    except ValueError:
        return None
    if ev == "CustomerReturns":
        if disp != "SELLABLE" or not q:
            return None
        kind, units = "returned", -abs(q)
    elif rs in ("M", "F") and disp == "SELLABLE":
        kind, units = "lost", -q
    elif rs == "P" and disp == "WAREHOUSE_DAMAGED":
        kind, units = "damaged", q
    elif rs == "5":
        kind, units = "unrecoverable", -q
    else:
        return None
    try:
        m, d, y = (row.get("Date") or "").strip().strip('"').split("/")
        day = date(int(y), int(m), int(d))
    except ValueError:
        return None
    key = "|".join((row.get(k) or "").strip() for k in ("Date and Time", "MSKU", "FNSKU", "Reason", "Disposition", "Quantity", "Fulfillment Center", "Reference ID"))
    return {"day": day, "sku": (row.get("MSKU") or "").strip(), "kind": kind, "units": units, "key": key}


def _disposal_row(row: dict) -> dict | None:
    """Removal order detail rows that are disposals (Amazon destroyed the units: recalls, stranded or seller-requested
    disposal). Dated the order's last update, when the disposed count was last added to."""
    if (row.get("order-type") or "").strip() != "Disposal":
        return None
    try:
        q = int(row.get("disposed-quantity") or 0)
        day = date.fromisoformat((row.get("last-updated-date") or "")[:10])
    except ValueError:
        return None
    sku = (row.get("sku") or "").strip()
    if q <= 0 or not sku:
        return None
    return {"day": day, "sku": sku, "units": q, "order": (row.get("order-id") or "").strip()}


async def disposal_sync() -> dict:
    """Units Amazon destroyed (Nick, Nov 8 2026), from GET_FBA_FULFILLMENT_REMOVAL_ORDER_DETAIL_DATA: every disposal
    order requested since 90 days before profit_start, replacing all 'disposed' write-off rows. Removals shipped to
    Nick (114 Lakeside Dr) are not written off here."""
    from . import inbound
    start = date.fromisoformat(await _setting("profit_start", "2026-01-01")) - timedelta(days=90)
    async with httpx.AsyncClient(timeout=120) as c:
        rows = await inbound._report(c, "GET_FBA_FULFILLMENT_REMOVAL_ORDER_DETAIL_DATA",
                                     datetime(start.year, start.month, start.day, tzinfo=timezone.utc), keep=_disposal_row)
    agg: dict = {}
    seen: set = set()
    for r in rows:
        k = (r["order"], r["sku"])
        if k in seen:
            continue
        seen.add(k)
        agg[(r["day"], r["sku"])] = agg.get((r["day"], r["sku"]), 0) + r["units"]
    async with db.pool.connection() as conn:
        async with conn.transaction():
            await conn.execute("DELETE FROM inv_writeoff WHERE kind = 'disposed'")
            async with conn.cursor() as cur:
                await cur.executemany("INSERT INTO inv_writeoff (day, sku, kind, units) VALUES (%s,%s,'disposed',%s)",
                                      [(d, sku, v) for (d, sku), v in agg.items()])
    status["disposals"] = {"rows": len(agg), "units": sum(agg.values()), "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    return status["disposals"]


def _pool_row(row: dict) -> dict | None:
    """Ledger rows that move units into, between or out of unsellable states (for destroyed_rows): every Adjustments,
    CustomerReturns and VendorReturns row on an unsellable disposition, plus moves out of / back into SELLABLE (Q/E
    out, P in)."""
    ev = (row.get("Event Type") or "").strip()
    if ev not in ("Adjustments", "CustomerReturns", "VendorReturns"):
        return None
    rs, disp = (row.get("Reason") or "").strip(), (row.get("Disposition") or "").strip()
    try:
        q = int(row.get("Quantity") or 0)
    except ValueError:
        return None
    if not q or not disp:
        return None
    if disp == "SELLABLE" and not (ev == "Adjustments" and ((rs in ("Q", "E") and q < 0) or (rs == "P" and q > 0))):
        return None
    try:
        m, d, y = (row.get("Date") or "").strip().strip('"').split("/")
        day = date(int(y), int(m), int(d))
    except ValueError:
        return None
    return {"day": day, "sku": (row.get("MSKU") or "").strip(), "event": ev, "reason": rs, "disp": disp, "qty": q,
            "ref": (row.get("Reference ID") or "").strip()}


def _ledger_keep(row: dict) -> dict | None:
    """Both views of a ledger row: write-off units (_adj_row) and unsellable-state moves (_pool_row)."""
    wo, pool = _adj_row(row), _pool_row(row)
    if wo is None and pool is None:
        return None
    key = "|".join((row.get(k) or "").strip() for k in ("Event Type", "Date and Time", "MSKU", "FNSKU", "Reason", "Disposition",
                                                         "Quantity", "Fulfillment Center", "Reference ID"))
    return {"wo": wo, "pool": pool, "key": key}


def destroyed_rows(rows: list[dict], start: date) -> list[tuple]:
    """Units Amazon destroyed whose cost the Profit page never charged (Nick, Nov 9 2026: "if they were for sure
    destroyed by Amazon we should expense it"). [(day, sku, units)] for days >= start.

    Each SKU's unsellable stock is tracked as queues per disposition (DEFECTIVE, EXPIRED, ...), units leaving taken from
    that day's arrivals first, then oldest first; each unit marked charged or not:
    - customer returns arriving unsellable: charged (their cost was charged at the sale);
    - moved out of sellable (Q/E) into WAREHOUSE_DAMAGED: charged (the "Damaged in warehouse" line);
    - moved out of sellable into any other unsellable state: not charged;
    - moved between unsellable states: keep their mark; found (F), transferred in (N) or anything unexplained: charged.
    Destroyed = reason D (destroyed) on any unsellable state, and reason O on DEFECTIVE (Amazon's authenticity
    disposals: sellable -> defective -> O, matching its "FBA Inventory has been disposed" emails). Only units not
    charged are counted. Disposal orders (recalls) leave as VendorReturns and are counted by disposal_sync instead;
    removals and lost units just leave the queues. Units sent to Nick are not written off here."""
    by: dict = {}
    for r in rows:
        by.setdefault(r["sku"], {}).setdefault(r["day"], []).append(r)
    out: dict = {}
    for sku, days in by.items():
        q: dict = {}          # disposition -> list of [charged flag, day added] (FIFO)
        today = [None]

        def add(disp, flags):
            q.setdefault(disp, []).extend([f, today[0]] for f in flags)

        def pop(disp, n):
            """Units leaving a state: ones that arrived the same day first (Amazon logs a unit's whole chain, e.g.
            sellable -> warehouse-damaged -> defective -> destroyed, on one day), then the oldest."""
            lst = q.setdefault(disp, [])
            same = [i for i in range(len(lst) - 1, -1, -1) if lst[i][1] == today[0]][:n]
            got = [lst[i][0] for i in same]
            for i in sorted(same, reverse=True):
                del lst[i]
            rest = n - len(got)
            got += [x[0] for x in lst[:rest]]
            del lst[:rest]
            return got + [True] * (n - len(got))   # units from before the ledger window: assume charged

        for day in sorted(days):
            rs = days[day]
            today[0] = day
            buf_s, buf_u = [], []
            for r in rs:   # 1. out of sellable
                if r["disp"] == "SELLABLE" and r["qty"] < 0:
                    buf_s += [False] * -r["qty"]
            for r in rs:   # 2. into warehouse-damaged (charged by the damaged line)
                if r["event"] == "Adjustments" and r["reason"] == "P" and r["disp"] == "WAREHOUSE_DAMAGED" and r["qty"] > 0:
                    n = r["qty"]
                    take = min(n, len(buf_s))
                    del buf_s[:take]
                    add("WAREHOUSE_DAMAGED", [True] * n)
            for r in rs:   # 3. customer returns arriving unsellable, found / transferred in
                if r["disp"] != "SELLABLE" and r["qty"] > 0 and (r["event"] == "CustomerReturns" or r["reason"] in ("F", "N", "3")):
                    add(r["disp"], [True] * r["qty"])
            for r in rs:   # 4. moves out of an unsellable state to another state
                if r["event"] == "Adjustments" and r["disp"] != "SELLABLE" and r["qty"] < 0 and r["reason"] in ("Q", "E"):
                    buf_u += pop(r["disp"], -r["qty"])
            for r in rs:   # 5. other moves into unsellable states
                if (r["event"] == "Adjustments" and r["reason"] == "P" and r["qty"] > 0
                        and r["disp"] not in ("SELLABLE", "WAREHOUSE_DAMAGED")):
                    n = r["qty"]
                    got = buf_u[:n]
                    del buf_u[:n]
                    rest = n - len(got)
                    got += buf_s[:rest]
                    del buf_s[:rest]
                    got += [True] * (n - len(got))
                    add(r["disp"], got)
            for r in rs:   # 6. everything else that leaves an unsellable state
                if r["disp"] == "SELLABLE" or r["qty"] >= 0:
                    continue
                if r["event"] == "Adjustments" and r["reason"] in ("Q", "E"):
                    continue   # handled in 4
                got = pop(r["disp"], -r["qty"])
                destroyed = r["event"] == "Adjustments" and (r["reason"] == "D" or (r["reason"] == "O" and r["disp"] == "DEFECTIVE"))
                if destroyed and day >= start:
                    n = sum(1 for g in got if not g)
                    if n:
                        out[(day, sku)] = out.get((day, sku), 0) + n
    return [(d, s, n) for (d, s), n in out.items()]


POOL_BACK_DAYS = 180   # ledger history kept before profit_start, so units already unsellable on Jan 1 have a known origin


async def ledger_sync(start: date) -> dict:
    """Write-off units from the inventory ledger, start..yesterday (reuses ledger reports the Reimbursements sync made),
    plus the unsellable-state rows (inv_ledger) and, from all of those, units Amazon destroyed that were never charged."""
    from . import inbound
    now = datetime.now(timezone.utc)
    pstart = date.fromisoformat(await _setting("profit_start", "2026-01-01"))
    async with httpx.AsyncClient(timeout=120) as c:
        rows = await inbound._ledger(c, datetime(start.year, start.month, start.day, tzinfo=timezone.utc), now, keep=_ledger_keep,
                                     need={"Adjustments", "CustomerReturns", "VendorReturns"})
    agg: dict = {}
    pool: list = []
    seen: set = set()
    occ: dict = {}
    for r in rows:
        # Overlapping ledger reports repeat rows, but one report can also hold identical real rows (two returns of a
        # SKU at one FC on one day): number each row's occurrence within its report, and skip only repeats of that.
        n = occ[(r.get("_doc"), r["key"])] = occ.get((r.get("_doc"), r["key"]), 0) + 1
        k2 = (r["key"], n)
        if k2 in seen:
            continue
        seen.add(k2)
        w, p = r["wo"], r["pool"]
        if w and w["sku"] and w["day"] >= max(start, pstart):
            k = (w["day"], w["sku"], w["kind"])
            agg[k] = agg.get(k, 0) + w["units"]
        if p and p["sku"] and p["day"] >= start:
            pool.append(p)
    last = max([k[0] for k in agg] + [p["day"] for p in pool], default=None)
    async with db.pool.connection() as conn:
        async with conn.transaction():
            await conn.execute("DELETE FROM inv_writeoff WHERE day >= %s AND day <= %s AND kind NOT IN ('disposed', 'destroyed')",
                               (start, last or start))
            await conn.execute("DELETE FROM inv_ledger WHERE day >= %s AND day <= %s", (start, last or start))
            async with conn.cursor() as cur:
                await cur.executemany("INSERT INTO inv_writeoff (day, sku, kind, units) VALUES (%s,%s,%s,%s)",
                                      [(k[0], k[1], k[2], v) for k, v in agg.items() if v])
                await cur.executemany("INSERT INTO inv_ledger (day, sku, event, reason, disp, qty, ref) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                                      [(p["day"], p["sku"], p["event"], p["reason"], p["disp"], p["qty"], p["ref"]) for p in pool])
            allrows = [dict(r) for r in await (await conn.execute(
                "SELECT day, sku, event, reason, disp, qty FROM inv_ledger ORDER BY day")).fetchall()]
            first = min((r["day"] for r in allrows), default=None)
            dest = destroyed_rows(allrows, pstart)
            await conn.execute("DELETE FROM inv_writeoff WHERE kind = 'destroyed'")
            async with conn.cursor() as cur:
                await cur.executemany("INSERT INTO inv_writeoff (day, sku, kind, units) VALUES (%s,%s,'destroyed',%s)", dest)
    status["ledger"] = {"start": start.isoformat(), "last_day": last.isoformat() if last else None, "rows": len(agg),
                        "pool_rows": len(pool), "pool_from": first.isoformat() if first else None,
                        "destroyed_units": sum(x[2] for x in dest), "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    return status["ledger"]


async def step() -> str:
    """One unit of work. Returns what it did ('' = nothing to do)."""
    t = today_pt()
    if _due(await _setting("profit_recent_at"), 3):
        for d in (t - timedelta(days=i) for i in range(3)):
            await pull_day(d)
        await fx_refresh(t - timedelta(days=20), t)
        await _set("profit_recent_at", datetime.now(timezone.utc).isoformat())
        return "recent"
    if _due(await _setting("profit_daily_at"), 20):
        for d in (t - timedelta(days=i) for i in range(3, 15)):
            await pull_day(d)
        try:
            if await _setting("profit_ledger_backfill"):
                await ledger_sync(t - timedelta(days=60))
            else:
                await ledger_sync(date.fromisoformat(await _setting("profit_start", "2026-01-01")) - timedelta(days=POOL_BACK_DAYS))
                await _set("profit_ledger_backfill", True)
        except Exception as e:   # the ledger report quota is small; try again next day
            status["ledger_error"] = str(e)[:300]
        try:
            await disposal_sync()
        except Exception as e:
            status["disposal_error"] = str(e)[:300]
        await _set("profit_daily_at", datetime.now(timezone.utc).isoformat())
        return "daily"
    miss = await missing_days(7)
    if miss:
        if not await _setting("profit_fx_backfill"):
            start = date.fromisoformat(await _setting("profit_start", "2026-01-01"))
            await fx_refresh(start - timedelta(days=7), t)
            await _set("profit_fx_backfill", True)
        for d in miss:
            await pull_day(d)
        return "backfill"
    return ""


async def loop() -> None:
    if not sellable.ENABLED:
        return
    await asyncio.sleep(90)
    while True:
        did = ""
        try:
            async with _lock:
                status["phase"] = "working"
                did = await step()
                status.update(last_pull=time.strftime("%Y-%m-%d %H:%M:%S"), last_error=None, phase=did or "idle")
        except Exception as e:
            status.update(last_error=str(e)[:300], phase="error")
            log.exception("profit pull failed")
        await asyncio.sleep(5 if did == "backfill" else 600)


async def repull(start: date, end: date) -> dict:
    """Engine: re-pull a date range now (in the background)."""
    async with _lock:
        d = end
        n = 0
        while d >= start:
            await pull_day(d)
            d -= timedelta(days=1)
            n += 1
    return {"days": n}


# ---------------------------------------------------------------- costs
async def save_costs(source: str, as_of: date, rows: list[dict]) -> dict:
    """rows: [{sku, asin?, cost}] — a cost of 0 or missing (InventoryLab: no active batch) is skipped."""
    keep = []
    for r in rows or []:
        sku = str(r.get("sku") or "").strip()
        try:
            c = float(r.get("cost") or 0)
        except (TypeError, ValueError):
            c = 0
        if sku and c > 0:
            keep.append((sku, as_of, source, round(c, 4), (str(r.get("asin") or "").strip().upper() or None)))
    async with db.pool.connection() as conn:
        async with conn.transaction():
            await conn.execute("DELETE FROM sku_costs WHERE source=%s AND as_of=%s", (source, as_of))
            async with conn.cursor() as cur:
                await cur.executemany("INSERT INTO sku_costs (sku, as_of, source, cost, asin) VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING", keep)
            await conn.execute(
                """INSERT INTO sku_asin (sku, asin) SELECT DISTINCT ON (sku) sku, asin FROM sku_costs
                   WHERE source=%s AND as_of=%s AND asin IS NOT NULL
                   ON CONFLICT (sku) DO UPDATE SET asin=EXCLUDED.asin""", (source, as_of))
    return {"saved": len(keep), "skipped": len(rows or []) - len(keep), "as_of": as_of.isoformat(), "source": source}


async def save_other(source: str, a: date, b: date, rows: list[dict]) -> dict:
    """Other income (QuickBooks card cash back): rows [{id, day, kind, amount, memo}] replace source's rows dated a..b."""
    keep, bad = [], 0
    for r in rows or []:
        try:
            d = date.fromisoformat(str(r.get("day")))
            amt = round(float(r.get("amount")), 2)
        except (TypeError, ValueError):
            bad += 1
            continue
        kind = str(r.get("kind") or "")
        rid = str(r.get("id") or "").strip()
        if kind not in OTHER_LINES or not rid or not (a <= d <= b):
            bad += 1
            continue
        keep.append((f"{source}:{rid}", d, kind, amt, str(r.get("memo") or "")[:200], source))
    async with db.pool.connection() as conn:
        async with conn.transaction():
            await conn.execute("DELETE FROM profit_other WHERE source=%s AND day BETWEEN %s AND %s", (source, a, b))
            async with conn.cursor() as cur:
                await cur.executemany(
                    """INSERT INTO profit_other (id, day, kind, amount, memo, source) VALUES (%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (id) DO UPDATE SET day=EXCLUDED.day, kind=EXCLUDED.kind, amount=EXCLUDED.amount,
                       memo=EXCLUDED.memo, source=EXCLUDED.source, loaded_at=now()""", keep)
    await _set("profit_other_loaded_at", datetime.now(timezone.utc).isoformat())
    return {"saved": len(keep), "skipped": bad, "start": a.isoformat(), "end": b.isoformat(), "source": source,
            "total": round(sum(x[3] for x in keep), 2)}


# ---------------------------------------------------------------- report
UNITS_SHIPPED = """SELECT fu.day, fu.marketplace, fu.sku, fu.shipped FROM fin_units fu
  WHERE fu.day BETWEEN %(a)s AND %(b)s AND fu.shipped > 0 AND (%(us)s = false OR fu.marketplace = 'Amazon.com')"""
UNITS_GIVEN = """SELECT t.day, 'inbound'::text AS marketplace, t.sku, t.shipped
  FROM unnest(%(d)s::date[], %(s)s::text[], %(q)s::int[]) AS t(day, sku, shipped)"""
UNITS_WRITTEN_OFF = """SELECT w.day, w.kind AS marketplace, w.sku, w.units AS shipped FROM inv_writeoff w
  WHERE w.day BETWEEN %(a)s AND %(b)s"""
COGS_SQL = """
WITH u AS ({units}), c AS (
  SELECT u.*,
    COALESCE(
      (SELECT sc.cost FROM sku_costs sc WHERE sc.sku = u.sku AND sc.as_of <= u.day ORDER BY sc.as_of DESC LIMIT 1),
      (SELECT sc.cost FROM sku_costs sc WHERE sc.sku = u.sku AND sc.as_of > u.day ORDER BY sc.as_of ASC LIMIT 1)) AS il_cost,
    (SELECT asin FROM sku_asin sa WHERE sa.sku = u.sku) AS asin
  FROM u
)
SELECT c.day, c.marketplace, c.sku, c.asin, c.shipped, c.il_cost,
  CASE WHEN c.il_cost IS NULL AND c.asin IS NOT NULL THEN
    (SELECT sum(oi.qty_ordered * oi.cost_per_unit) / NULLIF(sum(oi.qty_ordered), 0) FROM order_items oi WHERE upper(btrim(oi.asin)) = c.asin AND oi.cost_per_unit > 0)
  END AS ledger_cost
FROM c
"""


async def report(a: date, b: date, us_only: bool = False, inbound: bool = False, prep: bool = False) -> dict:
    # prep: ignored since Nov 8 2026 — prep is the real prep-center bills from the bank side now (no estimate, no toggle)
    async with db.pool.connection() as conn:
        fx = {}
        for r in await (await conn.execute("SELECT day, currency, usd FROM fx_rates WHERE day BETWEEN %s AND %s ORDER BY day",
                                             (a - timedelta(days=10), b))).fetchall():
            fx.setdefault(r["currency"], []).append((r["day"], float(r["usd"])))
        agg = await (await conn.execute(
            "SELECT day, currency, line, detail, amount FROM fin_agg WHERE day BETWEEN %s AND %s" + (" AND currency='USD'" if us_only else ""),
            (a, b))).fetchall()
        cogs_rows = await (await conn.execute(COGS_SQL.format(units=UNITS_SHIPPED), {"a": a, "b": b, "us": us_only})).fetchall()
        wo_rows = await (await conn.execute(COGS_SQL.format(units=UNITS_WRITTEN_OFF), {"a": a, "b": b, "us": us_only})).fetchall()
        wo_last = (await (await conn.execute("SELECT max(day) d FROM inv_writeoff")).fetchone())["d"]
        mi = await missing_inbound(a, b) if inbound else []
        if mi:
            wo_rows = list(wo_rows) + list(await (await conn.execute(COGS_SQL.format(units=UNITS_GIVEN), {
                "a": a, "b": b, "us": us_only, "d": [x[0] for x in mi], "s": [x[1] for x in mi], "q": [x[2] for x in mi]})).fetchall())
        inbound_synced = await _setting("inbound_synced_at")
        other_loaded = await _setting("profit_other_loaded_at")
        days = await (await conn.execute(
            "SELECT count(*) n, min(pulled_at) oldest, max(pulled_at) newest FROM fin_days WHERE day BETWEEN %s AND %s", (a, b))).fetchone()
        span = (b - a).days + 1
        contractor = await bank.contractor_rows(conn, a, b)
        recurring = await bank.recurring_rows(conn, a, b)
        other_rows = await (await conn.execute(
            "SELECT day, kind, amount, memo FROM profit_other WHERE day BETWEEN %s AND %s ORDER BY day", (a, b))).fetchall()
        cost_asof = await (await conn.execute("SELECT max(as_of) d, count(*) FILTER (WHERE as_of=(SELECT max(as_of) FROM sku_costs)) n FROM sku_costs")).fetchone()

    def rate(cur: str, d: date) -> float | None:
        if cur == "USD":
            return 1.0
        best = None
        for dd, v in fx.get(cur, []):
            if dd <= d:
                best = v
        return best if best is not None else (fx.get(cur) or [(None, None)])[-1][1]

    lines: dict = {}
    detail: dict = {}
    daily: dict = {}
    other_cur: dict = {}
    for r in agg:
        v = float(r["amount"])
        k = rate(r["currency"], r["day"])
        usd = v * k if k else 0.0
        lines[r["line"]] = lines.get(r["line"], 0.0) + usd
        dk = (r["line"], r["detail"], r["currency"])
        detail[dk] = detail.get(dk, 0.0) + usd
        dd = daily.setdefault(r["day"].isoformat(), {"income": 0.0, "fees": 0.0, "cogs": 0.0, "sales": 0.0, "units": 0})
        grp = next((g for g, _, ls in GROUPS if r["line"] in ls), "expense")
        if grp == "income":
            dd["income"] += usd
        elif grp == "cogs":
            dd["cogs"] += usd
        else:
            dd["fees"] += usd
        if r["line"] == "Sales":
            dd["sales"] += usd
        if r["currency"] != "USD":
            other_cur[r["currency"]] = other_cur.get(r["currency"], 0.0) + v

    cogs = 0.0
    units = costed_il = costed_ledger = 0
    uncosted: dict = {}
    for r in cogs_rows:
        q = int(r["shipped"])
        units += q
        c = r["il_cost"] if r["il_cost"] is not None else r["ledger_cost"]
        dd = daily.setdefault(r["day"].isoformat(), {"income": 0.0, "fees": 0.0, "cogs": 0.0, "sales": 0.0, "units": 0})
        dd["units"] += q
        if c is None:
            u = uncosted.setdefault(r["sku"], {"sku": r["sku"], "asin": r["asin"], "units": 0})
            u["units"] += q
            continue
        if r["il_cost"] is not None:
            costed_il += q
        else:
            costed_ledger += q
        cogs -= q * float(c)
        dd["cogs"] -= q * float(c)
    lines["COGS"] = cogs

    wo_units = wo_uncosted = ret_units = ret_uncosted = 0
    for r in wo_rows:
        q = int(r["shipped"])
        c = r["il_cost"] if r["il_cost"] is not None else r["ledger_cost"]
        ln = WO_KIND[r["marketplace"]]
        if r["marketplace"] == "returned":
            ret_units -= q
            if c is None:
                ret_uncosted -= q
                continue
        else:
            wo_units += q
            if c is None:
                wo_uncosted += q
                continue
        v = -q * float(c)
        lines[ln] = lines.get(ln, 0.0) + v
        detail[(ln, r["sku"] + (f" · {r['asin']}" if r["asin"] else ""), "USD")] = detail.get((ln, r["sku"] + (f" · {r['asin']}" if r["asin"] else ""), "USD"), 0.0) + v
        dd = daily.setdefault(r["day"].isoformat(), {"income": 0.0, "fees": 0.0, "cogs": 0.0, "sales": 0.0, "units": 0})
        dd["cogs"] += v

    # Card cash back (Nick, Nov 8 2026): QuickBooks' Cash Back / Bank & Credit Card Rewards postings from the Chase
    # Premier statement credits and the Amex early-pay discount, on the day they posted (as QuickBooks books them).
    for r in other_rows:
        ln = OTHER_LINES.get(r["kind"])
        if not ln:
            continue
        v = float(r["amount"])
        lines[ln] = lines.get(ln, 0.0) + v
        dk = (ln, f"{r['day'].isoformat()} · {r['memo'] or ''}".strip(" ·"), "USD")
        detail[dk] = detail.get(dk, 0.0) + v
        dd = daily.setdefault(r["day"].isoformat(), {"income": 0.0, "fees": 0.0, "cogs": 0.0, "sales": 0.0, "units": 0})
        dd["income" if v > 0 else "fees"] += v

    # Contractors (Nick, Nov 8 2026): Ariane's Wise payments and Leen's RealTime ACH payments out of Chase checking,
    # from the Hub's bank transactions (QuickBooks feed rows; payee as QuickBooks' rules assign it), on the bank date.
    contractor_pending = 0
    for r in contractor:
        v = r["amount"]
        lines[r["line"]] = lines.get(r["line"], 0.0) + v
        m = re.search(r"to (\d{4})\b", r["description"])
        what = f"{r['day'].isoformat()}" + (f" · to account …{m.group(1)}" if m else "") + (" · waiting for review in QuickBooks" if r["pending"] else "")
        detail[(r["line"], what, "USD")] = detail.get((r["line"], what, "USD"), 0.0) + v
        dd = daily.setdefault(r["day"].isoformat(), {"income": 0.0, "fees": 0.0, "cogs": 0.0, "sales": 0.0, "units": 0})
        dd["fees"] += v
        contractor_pending += 1 if r["pending"] else 0

    # Software & insurance (Nick, Nov 8 2026): recognised by merchant in the stored card/bank transactions (bank.RECURRING),
    # on the transaction date; the detail is by vendor.
    for r in recurring:
        v = r["amount"]
        lines[r["line"]] = lines.get(r["line"], 0.0) + v
        detail[(r["line"], r["vendor"], "USD")] = detail.get((r["line"], r["vendor"], "USD"), 0.0) + v
        dd = daily.setdefault(r["day"].isoformat(), {"income": 0.0, "fees": 0.0, "cogs": 0.0, "sales": 0.0, "units": 0})
        dd["cogs" if r["line"] in COGS_BANK_LINES else "fees"] += v

    groups = []
    tot = {"income": 0.0, "cogs": 0.0, "expense": 0.0, "opex": 0.0, "other": 0.0}
    for sec, name, ls in GROUPS:
        amt = sum(lines.get(x, 0.0) for x in ls)
        if not amt and name in ("Other Amazon adjustments", "Other Amazon fees", "Inventory written off", "Prep", "Cash back", "Contractors",
                                                "Software & apps", "Business insurance", "Shipping & postage",
                                                "Accounting & legal", "Memberships", "Bank & card fees", "Loan interest"):
            continue
        parts = []
        for x in ls:
            subs = sorted(((d, cu, v) for (ln, d, cu), v in detail.items() if ln == x and round(v, 2)), key=lambda z: -abs(z[2]))
            parts.append({"line": x, "amount": round(lines.get(x, 0.0), 2),
                          "detail": [{"what": d + ("" if cu == "USD" else f" ({cu})"), "amount": round(v, 2)} for d, cu, v in subs[:25]]})
        tot[sec] += amt
        groups.append({"section": sec, "name": name, "amount": round(amt, 2), "parts": parts})
    amazon_profit = tot["income"] + tot["cogs"] + tot["expense"]
    operating_profit = amazon_profit + tot["opex"]
    profit = operating_profit + tot["other"]
    series = []
    d = a
    while d <= b:
        x = daily.get(d.isoformat(), {"income": 0.0, "fees": 0.0, "cogs": 0.0, "sales": 0.0, "units": 0})
        series.append({"day": d.isoformat(), "sales": round(x["sales"], 2), "units": x["units"],
                       "profit": round(x["income"] + x["fees"] + x["cogs"], 2)})
        d += timedelta(days=1)
    return {
        "start": a.isoformat(), "end": b.isoformat(), "us_only": us_only,
        "groups": groups,
        "totals": {"income": round(tot["income"], 2), "cogs": round(tot["cogs"], 2), "expense": round(tot["expense"], 2),
                   "opex": round(tot["opex"], 2), "operating_profit": round(operating_profit, 2),
                   "other": round(tot["other"], 2), "amazon_profit": round(amazon_profit, 2), "profit": round(profit, 2), "sales": round(lines.get("Sales", 0.0), 2),
                   "margin": round(profit / tot["income"], 4) if tot["income"] else None},
        "daily": series,
        "coverage": {"days_loaded": days["n"], "days": span, "oldest_pull": days["oldest"], "newest_pull": days["newest"],
                     "units": units, "costed_inventorylab": costed_il, "costed_ledger": costed_ledger,
                     "uncosted_units": units - costed_il - costed_ledger,
                     "uncosted": sorted(uncosted.values(), key=lambda z: -z["units"])[:30],
                     "cost_snapshot": cost_asof["d"], "cost_snapshot_skus": cost_asof["n"],
                     "writeoff_units": wo_units, "writeoff_uncosted": wo_uncosted, "returned_units": ret_units, "returned_uncosted": ret_uncosted, "writeoff_through": wo_last,
                     "inbound_included": inbound, "inbound_units": sum(x[2] for x in mi), "inbound_synced": inbound_synced,
                     "recurring_payments": len(recurring),
                     "bank_through": await bank.coverage(),
                     "contractor_payments": len(contractor), "contractor_pending": contractor_pending,
                     "contractor_through": max((r["day"] for r in contractor), default=None),
                     "other_loaded": other_loaded, "cashback": {k: round(lines.get(OTHER_LINES[k], 0.0), 2) for k in CASHBACK_KINDS},
                     "loan_interest_through": {k: max((r["day"] for r in other_rows if r["kind"] == k), default=None) for k in ("sba_interest", "auto_interest")},
                     "other_currency": {k: round(v, 2) for k, v in other_cur.items()}},
        "status": {k: v for k, v in status.items()},
    }

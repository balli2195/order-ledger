"""Leads, stores and brands. Mirrors Airtable until cutover; afterwards this is the home."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import date, datetime
from zoneinfo import ZoneInfo
from typing import Any, Iterable

import httpx

from . import db, transparency
from .orders import Actor, LedgerError, _audit, _date, _money, _text, jsonable

log = logging.getLogger("ledger.leads")

LEAD_FIELDS = (
    "asin", "lead_date", "product_name", "sourced_by", "stores", "brands", "store_link", "cost",
    "promo_code", "va_notes", "feedback", "buy_qty", "qty_ordered", "buyer_notes",
    "lead_score_band", "lead_score_roi", "lead_score_notes", "claude_buy_qty", "claude_buy_note", "replen",
)
INT_FIELDS = {"buy_qty", "qty_ordered", "lead_score_band", "claude_buy_qty"}
LIST_FIELDS = {"stores", "brands"}

KEEPA_KEY = os.environ.get("KEEPA_KEY", "")
LEAD_SCORE_URL = os.environ.get("LEAD_SCORE_URL", "").rstrip("/")
LEAD_SCORE_KEY = os.environ.get("LEAD_SCORE_KEY", "")

SORTS = {
    "date": "l.lead_date {d} NULLS LAST, l.created_at {d}",
    "cost": "l.cost {d} NULLS LAST", "buy_qty": "l.buy_qty {d} NULLS LAST", "qty_ordered": "l.qty_ordered {d} NULLS LAST",
    "left": "l.left_to_buy {d} NULLS LAST", "band": "l.lead_score_band {d} NULLS LAST", "roi": "l.lead_score_roi {d} NULLS LAST",
    "claude_qty": "l.claude_buy_qty {d} NULLS LAST", "spend": "l.actual_spend {d} NULLS LAST", "asin": "l.asin {d}",
    "updated": "l.updated_at {d}",
    # store A-Z then brand A-Z within each day (Nick, Oct 30 2026); brand sort is brand then store
    "store": "lower(l.stores[1]) {d} NULLS LAST, lower(l.brands[1]) {d} NULLS LAST, l.created_at DESC",
    "brand": "lower(l.brands[1]) {d} NULLS LAST, lower(l.stores[1]) {d} NULLS LAST, l.created_at DESC",
}

LIST_COLS = (
    "l.id, l.airtable_id, l.asin, l.lead_date, l.product_name, l.sourced_by, l.stores, l.brands, l.store_link, l.cost, "
    "l.promo_code, l.va_notes, l.feedback, l.buy_qty, l.qty_ordered, l.buyer_notes, l.lead_score_band, l.lead_score_roi, "
    "l.claude_buy_qty, l.replen, l.expected_spend, l.actual_spend, l.left_to_buy, l.updated_at, l.created_at, l.set_id"
)


async def keepa_title(asin: str) -> str | None:
    """Amazon product title for an ASIN from Keepa (1 token). The same call caches the ASIN's hazmat flags."""
    if not KEEPA_KEY or not asin:
        return None
    from . import hazmat   # local import: hazmat imports db only
    info = (await hazmat.check([asin])).get((asin or "").strip().upper()) or {}
    return info.get("title")


# ---------------------------------------------------------------- settings

async def get_setting(key: str, default: Any = None) -> Any:
    async with db.pool.connection() as conn:
        cur = await conn.execute("SELECT value FROM settings WHERE key=%s", (key,))
        r = await cur.fetchone()
    return r["value"] if r else default


async def mode() -> str:
    return await get_setting("leads_mode", "mirror")


async def require_home() -> None:
    if await mode() != "home":
        raise LedgerError(
            "Stores and brands are still copied from Airtable; change them there until leads are switched over."
        )


async def bonus_params() -> tuple[float, str]:
    return float(await get_setting("bonus_rate", 0.012)), str(await get_setting("bonus_sourcer", "Ariane"))


# A lead earns the sourcer's commission only if he sourced it AND added it himself (Nick, Nov 4 2026): leads from Airtable
# carry who added them in sourced_by; leads added on the Hub also need created_by to be his login.
COMMISSION_COND = ("(l.sourced_by = %s AND (l.created_by IS NULL OR l.created_by IN "
                   "(SELECT u.id FROM users u WHERE lower(u.name) = lower(%s))))")


def _bonus_sql(rate: float, who: str) -> tuple[str, list]:
    return ("ROUND(COALESCE(l.expected_spend,0) * %s::numeric, 2) AS potential_bonus, "
            f"CASE WHEN {COMMISSION_COND} THEN ROUND(COALESCE(l.actual_spend,0) * %s::numeric, 2) ELSE 0 END AS bonus"), [rate, who, who, rate]


# ---------------------------------------------------------------- cleaning

def _int(v: Any, field: str) -> int | None:
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    try:
        return int(round(float(str(v).replace(",", ""))))
    except ValueError:
        raise LedgerError(f"{field} must be a whole number (got {v!r})")


def _names(v: Any) -> list[str]:
    if v is None:
        return []
    if isinstance(v, str):
        v = [x for x in re.split(r"[;,]", v)]
    return sorted({str(x).strip() for x in v if str(x).strip()})


def clean_lead(data: dict) -> dict:
    out: dict[str, Any] = {}
    for k in LEAD_FIELDS:
        if k not in data:
            continue
        v = data[k]
        if k == "asin":
            s = _text(v)
            out[k] = s.upper() if s else None
        elif k == "lead_date":
            out[k] = _date(v) if v not in (None, "") else None
        elif k == "cost":
            out[k] = _money(v, "cost")
        elif k == "lead_score_roi":
            out[k] = None if v in (None, "") else round(float(v), 4)
        elif k in INT_FIELDS:
            out[k] = _int(v, k)
        elif k in LIST_FIELDS:
            out[k] = _names(v)
        elif k == "replen":
            out[k] = bool(v) and str(v).lower() not in ("false", "0", "no")
        else:
            out[k] = _text(v)
    return out


# ---------------------------------------------------------------- reads

def _where(f: dict) -> tuple[list[str], list]:
    w, a = [], []
    if f.get("q"):
        q = f"%{str(f['q']).strip()}%"
        w.append("(l.asin ILIKE %s OR l.product_name ILIKE %s OR array_to_string(l.stores,' ') ILIKE %s OR "
                 "array_to_string(l.brands,' ') ILIKE %s OR l.va_notes ILIKE %s OR l.buyer_notes ILIKE %s OR "
                 "l.promo_code ILIKE %s OR l.store_link ILIKE %s)")
        a += [q] * 8
    if f.get("asin"):
        w.append("upper(l.asin) = upper(%s)"); a.append(str(f["asin"]).strip())
    if f.get("store"):
        w.append("EXISTS (SELECT 1 FROM unnest(l.stores) s WHERE s ILIKE %s)"); a.append(f"%{f['store'].strip()}%")
    if f.get("brand"):
        w.append("EXISTS (SELECT 1 FROM unnest(l.brands) b WHERE b ILIKE %s)"); a.append(f"%{f['brand'].strip()}%")
    if f.get("date_from"):
        w.append("l.lead_date >= %s"); a.append(_date(f["date_from"]))
    if f.get("date_to"):
        w.append("l.lead_date <= %s"); a.append(_date(f["date_to"]))
    if f.get("sourced_by"):
        w.append("l.sourced_by = %s"); a.append(f["sourced_by"])
    if f.get("ordered") in (True, "1", "true", "yes"):
        w.append("COALESCE(l.qty_ordered,0) > 0")
    if f.get("left") in (True, "1", "true", "yes"):
        w.append("COALESCE(l.left_to_buy,0) > 0")
    if f.get("unscored") in (True, "1", "true", "yes"):
        w.append("l.lead_score_band IS NULL")
    if f.get("band_min") not in (None, ""):
        w.append("l.lead_score_band >= %s"); a.append(int(f["band_min"]))
    if f.get("roi_min") not in (None, ""):   # Nick, Nov 5 2026: predicted ROI replaces the band in the lead list
        w.append("l.lead_score_roi >= %s"); a.append(float(f["roi_min"]))
    if f.get("replen") in (True, "1", "true", "yes"):
        w.append("l.replen")
    return w, a


GROUP = "PARTITION BY COALESCE(l.set_id, l.id)"   # a lead set sorts as one unit; a lead on its own is its own group


def _group_order(order: str) -> str:
    """Turn 'expr DIR [NULLS LAST], ...' into the same order applied to each set as a whole: a set takes the place of its
    best member (max for DESC, min for ASC), and its members stay together in the order they were entered."""
    parts = []
    for p in [x.strip() for x in order.split(",") if x.strip()]:
        m = re.match(r"^(.*?)\s+(ASC|DESC)(\s+NULLS LAST)?$", p, re.I)
        if not m:
            parts.append(p)
            continue
        expr, d, nl = m.group(1), m.group(2).upper(), m.group(3) or ""
        parts.append(f"{'max' if d == 'DESC' else 'min'}({expr}) OVER ({GROUP}) {d}{nl}")
    return ", ".join(parts + ["COALESCE(l.set_id, l.id)", "l.created_at DESC"])


async def sale_window() -> tuple[str, str] | None:
    """The current Sephora sale (settings sephora_sale = {start, end, name}); Nick, Nov 5 2026: flag an ASIN that's in more
    than one Sephora lead during this sale only."""
    from datetime import date as _d
    v = await get_setting("sephora_sale", None) or {}
    try:
        return _d.fromisoformat(str(v["start"])).isoformat(), _d.fromisoformat(str(v["end"])).isoformat()
    except (KeyError, TypeError, ValueError):
        return None


SEPH = "EXISTS (SELECT 1 FROM unnest({t}.stores) s WHERE s ILIKE 'sephora%%')"


def _sale_dup_sql(win: tuple[str, str] | None) -> str:
    if not win:
        return "NULL::int AS sale_dup_n"
    a, b = win   # ISO dates checked by sale_window()
    return (f"(CASE WHEN l.lead_date BETWEEN '{a}' AND '{b}' AND {SEPH.format(t='l')} THEN "
            f"(SELECT count(DISTINCT COALESCE(d.set_id, d.id)) FROM leads d WHERE upper(btrim(d.asin)) = upper(btrim(l.asin)) AND d.lead_date BETWEEN '{a}' AND '{b}' "
            f"AND {SEPH.format(t='d')}) END) AS sale_dup_n")


async def list_leads(filters: dict, sort: str = "date", desc: bool = True, limit: int = 200, offset: int = 0, day_list: list | None = None) -> dict:
    w, a = _where(filters)
    if w:   # a filter that matches one lead of a set shows the whole set (Nick, Nov 2 2026)
        cond = " AND ".join(w)
        # Find the matching ids once (a text search scans every lead, ~0.5 s); the list, totals and day totals
        # below then reuse them instead of repeating the scan (Nov 10 2026).
        # (written as two index-friendly lookups; an OR across the two made Postgres scan every lead)
        async with db.pool.connection() as conn:
            cur = await conn.execute(
                f"SELECT l.id FROM leads l WHERE {cond} UNION SELECT m.id FROM leads m WHERE m.set_id IN "
                f"(SELECT l.set_id FROM leads l WHERE l.set_id IS NOT NULL AND {cond})", a + a)
            ids = [r["id"] for r in await cur.fetchall()]
        w, a = ["l.id = ANY(%s::uuid[])"], [ids]
    where = ("WHERE " + " AND ".join(w)) if w else ""
    order = SORTS.get(sort, SORTS["date"]).format(d="DESC" if desc else "ASC")
    if sort != "date":
        # Leads are shown grouped by day: keep days together (newest first) and sort within each day.
        order = "l.lead_date DESC NULLS LAST, " + order
    order = _group_order(order)
    rate, who = await bonus_params()
    bsql, bargs = _bonus_sql(rate, who)
    win = await sale_window()
    limit = max(1, min(int(limit), 1000))
    async with db.pool.connection() as conn:
        cur = await conn.execute(
            f"WITH tb AS MATERIALIZED (SELECT asin, key FROM transparency_brands) "
            f"SELECT {LIST_COLS}, {bsql}, ls.name AS set_name, count(*) OVER ({GROUP}) AS set_shown, "
            f"max(l.lead_date) OVER ({GROUP}) AS group_date, hf.level AS hazmat_level, hf.fba_eligible, hf.fba_reasons, hf.fba_checked_at, hf.list_ok, hf.list_checked_at, "
            f"(is_generic_brand(hf.amz_brand) OR is_generic_brand(hf.brand)) AS generic, "
            f"(SELECT EXISTS (SELECT 1 FROM jsonb_array_elements(ca.issues) x WHERE x->>'severity' = 'ERROR') FROM catalog_adds ca WHERE ca.asin = upper(btrim(l.asin))) AS cat_bad, "
            # leads of the same ASIN inside one set count once: a set isn't a duplicate (Nick, Nov 5 2026)
            f"(SELECT count(DISTINCT COALESCE(d.set_id, d.id)) FROM leads d WHERE upper(d.asin) = upper(l.asin) AND d.lead_date = l.lead_date) AS same_day_n, "
            f"{_sale_dup_sql(win)}, "
            f"(SELECT min(t.email_date) FROM transparency_notices t WHERE t.asin = upper(btrim(l.asin))) AS transparency_since, "
            f"EXISTS (SELECT 1 FROM transparency_notices t WHERE t.asin = upper(btrim(l.asin))) AS transparency, "
            f"(SELECT array_agg(DISTINCT tb.asin) FROM tb WHERE tb.asin <> upper(btrim(l.asin)) AND tb.key IN "
            f"(SELECT brand_key(b) FROM unnest(l.brands) b UNION SELECT brand_key(hf.brand))) AS tp_brand_asins, "
            f"ARRAY(SELECT brand_key(b) FROM unnest(l.brands) b UNION SELECT brand_key(hf.brand) UNION SELECT brand_key(hf.amz_brand)) AS bkeys "
            f"FROM leads l "
            f"LEFT JOIN asin_flags hf ON hf.asin = upper(btrim(l.asin)) LEFT JOIN lead_sets ls ON ls.id = l.set_id "
            f"{where} ORDER BY {order} LIMIT %s OFFSET %s",
            bargs + a + [limit, int(offset)],
        )
        rows = [jsonable(dict(r)) for r in await cur.fetchall()]
        lv = await transparency.leaving_keys(conn)   # brands Amazon is closing to third-party sellers (Dec 2, 2026)
        for r in rows:
            ks = r.pop("bkeys", None) or []
            hit = next((lv[k] for k in ks if k in lv), None)
            if hit:
                r["leaving"] = hit
        cur = await conn.execute(
            f"SELECT count(*) n, COALESCE(sum(l.expected_spend),0) expected, COALESCE(sum(l.actual_spend),0) actual, "
            f"COALESCE(sum(l.qty_ordered),0) units, "
            f"ROUND(COALESCE(sum(CASE WHEN {COMMISSION_COND} THEN l.actual_spend ELSE 0 END),0) * %s::numeric, 2) bonus, "
            f"count(*) FILTER (WHERE COALESCE(l.qty_ordered,0)>0) bought "
            f"FROM leads l {where}",
            [who, who, rate] + a,
        )
        totals = jsonable(dict(await cur.fetchone()))
        days = sorted({r["lead_date"] for r in rows if r.get("lead_date")})
        if day_list:   # extra days whose totals the page wants refreshed (rows carry dates as text)
            days = sorted(set(days) | {d.isoformat() if hasattr(d, "isoformat") else str(d) for d in day_list})
        day_totals = {}
        if days:
            w2 = w + ["l.lead_date = ANY(%s::date[])"]
            cur = await conn.execute(
                f"SELECT l.lead_date, count(*) n, count(*) FILTER (WHERE COALESCE(l.qty_ordered,0)>0) bought, "
                f"COALESCE(sum(l.qty_ordered),0) units, COALESCE(sum(l.actual_spend),0) actual, "
                f"COALESCE(sum(l.expected_spend),0) expected, COALESCE(sum(l.claude_buy_qty * l.cost),0) claude_spend, "
                f"count(l.claude_buy_qty) claude_n FROM leads l WHERE {' AND '.join(w2)} GROUP BY l.lead_date",
                a + [days],
            )
            day_totals = {str(r["lead_date"]): jsonable({k: v for k, v in r.items() if k != "lead_date"}) for r in await cur.fetchall()}
    return {"leads": rows, "totals": totals, "days": day_totals, "offset": offset, "limit": limit}


async def get_lead(lead_id: str | None = None, airtable_id: str | None = None) -> dict | None:
    rate, who = await bonus_params()
    bsql, bargs = _bonus_sql(rate, who)
    key, val = ("l.airtable_id", airtable_id) if airtable_id else ("l.id", lead_id)
    async with db.pool.connection() as conn:
        try:
            cur = await conn.execute(f"SELECT l.*, {bsql} FROM leads l WHERE {key}=%s", bargs + [val])
        except Exception as e:
            if "uuid" in str(e).lower():
                raise LedgerError(f"{val!r} isn't a valid lead id")
            raise
        r = await cur.fetchone()
        if not r:
            return None
        lead = jsonable(dict(r))
        # Other leads of the same ASIN (history), newest first.
        if lead.get("asin"):
            cur = await conn.execute(
                "SELECT id, lead_date, stores, cost, buy_qty, qty_ordered, sourced_by, buyer_notes FROM leads "
                "WHERE upper(asin)=upper(%s) AND id<>%s ORDER BY lead_date DESC NULLS LAST LIMIT 30",
                (lead["asin"], r["id"]),
            )
            lead["same_asin"] = [jsonable(dict(x)) for x in await cur.fetchall()]
            win = await sale_window()
            lead["sale_dups"] = []
            if win:
                cur = await conn.execute(
                    f"SELECT l.id, l.set_id, l.lead_date, l.sourced_by, l.cost, l.buy_qty, l.qty_ordered FROM leads l "
                    f"WHERE upper(btrim(l.asin))=upper(btrim(%s)) AND l.lead_date BETWEEN %s AND %s AND {SEPH.format(t='l')} "
                    f"ORDER BY l.lead_date, l.created_at", (lead["asin"], win[0], win[1]))
                ds = [jsonable(dict(x)) for x in await cur.fetchall()]
                if len({x["set_id"] or x["id"] for x in ds}) > 1 and any(x["id"] == lead["id"] for x in ds):
                    lead["sale_dups"] = ds
                    lead["sale_window"] = list(win)
            cur = await conn.execute("SELECT level, hazmat_info, fba_ever, amazon_ever, checked_at, fba_eligible, fba_reasons, fba_checked_at, "
                                     "list_ok, list_reasons, list_checked_at, brand AS keepa_brand, amz_brand, "
                                     "(is_generic_brand(amz_brand) OR is_generic_brand(brand)) AS generic "
                                     "FROM asin_flags WHERE asin=upper(btrim(%s))", (lead["asin"],))
            hz = await cur.fetchone()
            lead["hazmat"] = jsonable(dict(hz)) if hz else None
            lead["hazmat_level"] = hz["level"] if hz else None
            lead["fba_eligible"] = hz["fba_eligible"] if hz else None
            lead["fba_reasons"] = list(hz["fba_reasons"] or []) if hz else []
            lead["list_ok"] = hz["list_ok"] if hz else None
            lead["list_reasons"] = (hz["list_reasons"] or []) if hz else []
            lead["generic"] = bool(hz and hz["generic"])
            lead["amz_brand"] = (hz["amz_brand"] or hz["keepa_brand"]) if hz else None
            cur = await conn.execute("SELECT count(DISTINCT COALESCE(set_id, id)) n FROM leads WHERE upper(asin)=upper(%s) AND lead_date=%s", (lead["asin"], r["lead_date"]))
            lead["same_day_n"] = (await cur.fetchone())["n"]
        cur = await conn.execute("SELECT qty, store, order_ref, order_date, reason, at FROM lead_cancellations WHERE lead_id=%s ORDER BY order_date, at",
                                 (r["id"],))
        lead["cancellations"] = [jsonable(dict(x)) for x in await cur.fetchall()]
        if lead.get("asin"):
            cur = await conn.execute("SELECT status, sku, added_by_hub, issues, error, created_at, checked_at, price FROM catalog_adds WHERE asin=upper(btrim(%s))",
                                     (lead["asin"],))
            c = await cur.fetchone()
            lead["catalog"] = jsonable(dict(c)) if c else None
            # your SKU(s) for this ASIN, for the Seller Central (SKU Central) button
            cur = await conn.execute(
                """SELECT sku FROM (SELECT sku, 0 o FROM catalog_adds WHERE asin=upper(btrim(%s)) AND sku IS NOT NULL
                       UNION SELECT sku, 1 FROM inbound_skus WHERE upper(asin)=upper(btrim(%s))) x ORDER BY o, sku""",
                (lead["asin"], lead["asin"]))
            lead["skus"] = list(dict.fromkeys(x["sku"] for x in await cur.fetchall()))
    if lead.get("asin"):
        lead["transparency"] = await transparency.get(lead["asin"])
        lead["tp_brand"] = await transparency.brand_matches(lead["asin"])
        lead["leaving"] = await transparency.leaving_for_asin(lead["asin"])
    if lead.get("set_id"):
        async with db.pool.connection() as conn:
            cur = await conn.execute("SELECT name FROM lead_sets WHERE id=%s", (lead["set_id"],))
            r = await cur.fetchone()
            lead["set_name"] = r["name"] if r else None
            cur = await conn.execute("SELECT id, asin, product_name, lead_date, cost, buy_qty, qty_ordered FROM leads WHERE set_id=%s ORDER BY created_at",
                                     (lead["set_id"],))
            lead["set_members"] = [jsonable(dict(x)) for x in await cur.fetchall()]
    return lead


async def lead_choices() -> dict:
    async with db.pool.connection() as conn:
        out = {}
        cur = await conn.execute("SELECT name, can_source FROM stores ORDER BY name")
        out["stores"] = [jsonable(dict(r)) for r in await cur.fetchall()]
        cur = await conn.execute("SELECT name FROM brands ORDER BY name")
        out["brands"] = [jsonable(dict(r)) for r in await cur.fetchall()]
    out["sourcers"] = await get_setting("sourcers", ["Ariane", "Nick"])
    out["mode"] = await mode()
    out["bonus_rate"], out["bonus_sourcer"] = await bonus_params()
    out["last_sync"] = await get_setting("leads_last_sync", None)
    return out


async def store_stats(kind: str = "stores", q: str | None = None) -> list[dict]:
    if kind not in ("stores", "brands"):
        raise LedgerError("kind must be stores or brands")
    col = kind
    args: list = []
    where = ""
    if q:
        where = "WHERE t.name ILIKE %s"; args.append(f"%{q}%")
    async with db.pool.connection() as conn:
        cur = await conn.execute(
            f"""SELECT t.name, {'t.can_source, ' if kind == 'stores' else ''}COALESCE(s.leads,0) leads, COALESCE(s.spend,0) spend,
                       COALESCE(s.units,0) units, s.last_date,
                       CASE WHEN s.last_date IS NULL THEN NULL ELSE (current_date - s.last_date) END AS days_since
                FROM {kind} t
                LEFT JOIN (SELECT x AS name, count(*) leads, sum(actual_spend) spend, sum(qty_ordered) units,
                                  max(lead_date) last_date
                           FROM leads, unnest({col}) x GROUP BY x) s ON s.name = t.name
                {where} ORDER BY COALESCE(s.spend,0) DESC, t.name""",
            args,
        )
        return [jsonable(dict(r)) for r in await cur.fetchall()]


# ---------------------------------------------------------------- writes (home mode only)

async def _notify(conn, op: str, ids: Iterable, by: str | None, src: str) -> None:
    ids = [str(i) for i in ids]
    payload = {"t": "lead", "op": op, "by": by, "src": src}
    if len(ids) <= 50:
        payload["ids"] = ids
    else:
        payload["op"] = "reload"
    await conn.execute("SELECT pg_notify('ledger', %s)", (json.dumps(payload),))


async def _ensure_names(conn, kind: str, names: list[str]) -> list[str]:
    """Add store / brand names that don't exist yet and return the names to store on the lead. A name that exists in
    another capitalisation ('DIOR' from the Sephora catalog vs Nick's 'Dior') reuses the existing one (Nov 20, 2026)."""
    out = []
    pref = "can_source DESC, " if kind == "stores" else ""
    for n in names:
        cur = await conn.execute(f"SELECT name FROM {kind} WHERE lower(name)=lower(%s) ORDER BY (name=%s) DESC, "
                                 f"{pref}created_at LIMIT 1", (n, n))
        hit = await cur.fetchone()
        if hit:
            out.append(hit["name"])
            continue
        await conn.execute(f"INSERT INTO {kind} (name) VALUES (%s) ON CONFLICT DO NOTHING", (n,))
        out.append(n)
    return out


async def create_lead(actor: Actor, data: dict, audit_extra: dict | None = None) -> dict:
    f = clean_lead(data)
    if not f.get("asin") and not f.get("store_link"):
        raise LedgerError("A lead needs at least an ASIN or a store link")
    if f.get("asin") and not re.fullmatch(r"[A-Z0-9]{10}", f["asin"]):
        raise LedgerError(f"ASIN should be 10 letters/digits (got {f['asin']!r})")
    f.setdefault("lead_date", datetime.now(ZoneInfo("America/Chicago")).date())
    if f.get("asin") and not f.get("product_name"):
        f["product_name"] = await keepa_title(f["asin"])   # also caches the hazmat flags
        if not f["product_name"]:
            f.pop("product_name")
    elif f.get("asin"):
        from . import hazmat
        if not await hazmat.is_fresh(f["asin"]):
            await hazmat.check([f["asin"]])
    if f.get("asin"):   # can Nick send it to FBA? Amazon's own answer (about 1 s)
        from . import sellable
        try:
            await sellable.ensure(f["asin"])
        except Exception as e:
            log.warning("eligibility check failed for %s: %s", f["asin"], e)
    async with db.pool.connection() as conn:
        async with conn.transaction():
            for k_ in ("stores", "brands"):
                if f.get(k_):
                    f[k_] = await _ensure_names(conn, k_, f[k_])
            cols = list(f) + ["created_by", "updated_by"]
            cur = await conn.execute(
                f"INSERT INTO leads ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) RETURNING *",
                list(f.values()) + [actor.user_id, actor.user_id],
            )
            row = await cur.fetchone()
            await _audit(conn, actor, "create", "lead", row["id"], None, None, {**{k: row[k] for k in f}, **(audit_extra or {})})
            await _notify(conn, "upsert", [row["id"]], actor.label, actor.source)
    maybe_score(row["id"], row)
    return await get_lead(str(row["id"]))


# What a duplicated lead keeps. Everything else starts blank: feedback, buy qty, ordered, buyer notes ("sold out", "Canceling"),
# the Lead Score and Claude qty (both worked out again for today), the set and the Airtable id.
DUP_FIELDS = ("asin", "product_name", "stores", "brands", "store_link", "cost", "promo_code", "va_notes", "replen")


async def duplicate_lead(actor: Actor, lead_id: str, confirm: bool = False) -> dict:
    """Copy a lead to today (Central), sourced by whoever copied it (Nick, Dec 7 2026). The original isn't touched.
    If the ASIN already has a lead today, nothing is made unless confirm is set: {"needs_confirm": True, "asin", "existing"}."""
    src = await get_lead(lead_id)
    if not src:
        raise LedgerError("Lead not found")
    today = datetime.now(ZoneInfo("America/Chicago")).date()
    asin = (src.get("asin") or "").strip()
    if asin and not confirm:
        async with db.pool.connection() as conn:
            cur = await conn.execute("SELECT count(*) n FROM leads WHERE upper(btrim(asin))=upper(%s) AND lead_date=%s", (asin, today))
            n = (await cur.fetchone())["n"]
        if n:
            return {"needs_confirm": True, "asin": asin, "existing": n}
    data = {k: src.get(k) for k in DUP_FIELDS}
    data.update(lead_date=today.isoformat(), sourced_by=actor.label)
    return await create_lead(actor, data, {"duplicated_from": str(src["id"])})


async def update_leads(actor: Actor, changes: list[dict]) -> list[str]:
    mirror = await mode() != "home"
    touched = []
    rescore = []
    async with db.pool.connection() as conn:
        async with conn.transaction():
            for ch in changes:
                lid = ch.get("id")
                f = clean_lead({k: v for k, v in ch.items() if k != "id"})
                if not lid or not f:
                    raise LedgerError("Each change needs a lead id and at least one field")
                cur = await conn.execute("SELECT * FROM leads WHERE id=%s FOR UPDATE", (lid,))
                before = await cur.fetchone()
                if not before:
                    raise LedgerError(f"Lead {lid} not found")
                for k_ in ("stores", "brands"):
                    if f.get(k_):
                        f[k_] = await _ensure_names(conn, k_, f[k_])
                sets = ", ".join(f"{k}=%s" for k in f)
                extra_set = ""
                extra_args: list = []
                if mirror and before["airtable_id"]:
                    extra_set = ", local_edits=(SELECT array_agg(DISTINCT x) FROM unnest(local_edits || %s::text[]) x)"
                    extra_args = [list(f)]
                cur = await conn.execute(
                    f"UPDATE leads SET {sets}, updated_at=now(), updated_by=%s{extra_set} WHERE id=%s RETURNING *",
                    list(f.values()) + [actor.user_id] + extra_args + [lid],
                )
                after = await cur.fetchone()
                await _audit(conn, actor, "update", "lead", lid, None,
                             {k: before[k] for k in f}, {k: after[k] for k in f})
                touched.append(str(lid))
                if {"asin", "cost", "store_link"} & set(f) and "lead_score_band" not in f:
                    rescore.append(after)
            await _notify(conn, "upsert", touched, actor.label, actor.source)
    for r in rescore:
        maybe_score(r["id"], r, force=True)
    changed_asins = [c.get("asin") for c in changes if c.get("asin")]
    if changed_asins:   # new ASIN on a lead: check its hazmat flags in the background
        asyncio.create_task(_check_new_asins(changed_asins))
    return touched


async def _check_new_asins(asins: list) -> None:
    from . import hazmat, sellable
    todo = [a for a in asins if not await hazmat.is_fresh(a)]
    if todo:
        await hazmat.check(todo)
    for a in asins:
        await sellable.ensure(a)


async def delete_leads(actor: Actor, ids: list[str]) -> int:
    async with db.pool.connection() as conn:
        async with conn.transaction():
            n = 0
            for lid in ids:
                cur = await conn.execute("DELETE FROM leads WHERE id=%s RETURNING *", (lid,))
                before = await cur.fetchone()
                if not before:
                    raise LedgerError(f"Lead {lid} not found")
                if before["airtable_id"]:
                    # Airtable still has it; remember the deletion so the copy doesn't bring it back.
                    await conn.execute(
                        "INSERT INTO lead_tombstones (airtable_id, user_id) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                        (before["airtable_id"], actor.user_id))
                await _audit(conn, actor, "delete", "lead", lid, None, dict(before), None)
                n += 1
            await _notify(conn, "delete", ids, actor.label, actor.source)
    return n


async def set_can_source(actor: Actor, kind: str, name: str, value: bool) -> None:
    await require_home()
    if kind != "stores":
        # Nick, Nov 20 2026: brands have no can-source flag; Amazon's restriction check decides which brands he can sell.
        raise LedgerError("Only stores have a can-source setting. Brand restrictions come from Amazon's restriction check.")
    async with db.pool.connection() as conn:
        async with conn.transaction():
            cur = await conn.execute(
                f"UPDATE {kind} SET can_source=%s, updated_at=now() WHERE name=%s RETURNING name", (bool(value), name))
            if not await cur.fetchone():
                raise LedgerError(f"No {kind[:-1]} named {name!r}")
            await _audit(conn, actor, "update", kind[:-1], None, None, None, {"name": name, "can_source": bool(value)})
            await conn.execute("SELECT pg_notify('ledger', %s)", (json.dumps({"t": "store", "op": "reload"}),))


async def make_home(actor: Actor) -> None:
    async with db.pool.connection() as conn:
        async with conn.transaction():
            await conn.execute("UPDATE settings SET value='\"home\"' WHERE key='leads_mode'")
            await _audit(conn, actor, "update", "setting", None, None, {"leads_mode": "mirror"}, {"leads_mode": "home"})
            await conn.execute("SELECT pg_notify('ledger', %s)", (json.dumps({"t": "lead", "op": "mode"}),))


# ---------------------------------------------------------------- Lead Score

_score_tasks: set[asyncio.Task] = set()


def maybe_score(lead_id, row: dict, force: bool = False) -> None:
    """Score in the background when the lead has an ASIN, cost and store link (and no band yet, unless forced)."""
    if not LEAD_SCORE_URL or not LEAD_SCORE_KEY:
        return
    if not (row.get("asin") and row.get("cost") and row.get("store_link")):
        return
    if row.get("lead_score_band") is not None and not force:
        return
    t = asyncio.create_task(score_lead(str(lead_id)))
    _score_tasks.add(t)
    t.add_done_callback(_score_tasks.discard)


async def score_lead(lead_id: str) -> dict:
    """Ask the Lead Score server (read-only /preview) and save band, predicted ROI and notes on the lead."""
    if not LEAD_SCORE_URL or not LEAD_SCORE_KEY:
        raise LedgerError("Lead Score server isn't configured")
    async with db.pool.connection() as conn:
        cur = await conn.execute("SELECT asin, cost, store_link, lead_date, sourced_by FROM leads WHERE id=%s", (lead_id,))
        r = await cur.fetchone()
    if not r:
        raise LedgerError("Lead not found")
    if not (r["asin"] and r["cost"] and r["store_link"]):
        raise LedgerError("Scoring needs an ASIN, a cost and a store link")
    params = {"asin": r["asin"], "cost": str(r["cost"]), "url": r["store_link"],
              "date": (r["lead_date"] or date.today()).isoformat(), "lead_id": str(lead_id)}
    if (r["sourced_by"] or "") == "Claude":   # an approved Sephora suggestion: the cost is the store's own price, no store uplift
        params["store_cost"] = "0"           # (the uplift corrects VA costs that net out Nick's outside cash back; Nick, Nov 23, 2026)
    try:
        async with httpx.AsyncClient(timeout=180) as c:
            resp = await c.get(f"{LEAD_SCORE_URL}/preview", params=params, headers={"X-Key": LEAD_SCORE_KEY})
        s = resp.json()
    except Exception as e:
        log.warning("lead score failed for %s: %s", lead_id, e)
        return {"ok": False, "why": str(e)}
    if not s.get("ok"):
        return {"ok": False, "why": s.get("why") or s.get("error") or "not scored"}
    async with db.pool.connection() as conn:
        async with conn.transaction():
            await conn.execute(
                "UPDATE leads SET lead_score_band=%s, lead_score_roi=%s, lead_score_notes=%s, lead_score_at=now(), updated_at=now(), "
                "local_edits=CASE WHEN airtable_id IS NULL THEN local_edits ELSE (SELECT array_agg(DISTINCT x) FROM "
                "unnest(local_edits || ARRAY['lead_score_band','lead_score_roi','lead_score_notes']) x) END WHERE id=%s",
                (s.get("band"), round(float(s.get("pred_roi") or 0), 4), s.get("notes"), lead_id),
            )
            await _notify(conn, "upsert", [lead_id], "Lead Score", "api")
    return {"ok": True, "band": s.get("band"), "pred_roi": s.get("pred_roi")}


# ---------------------------------------------------------------- engine API (lead scoring / buy qty jobs)

ENGINE_FIELDS = {"claude_buy_qty": "claude_buy_qty", "claude_buy_note": "claude_buy_note",
                 "lead_score_band": "lead_score_band", "lead_score_pred_roi": "lead_score_roi",
                 "lead_score_roi": "lead_score_roi", "lead_score_notes": "lead_score_notes"}
ENGINE_ACTOR = Actor(None, "Claude engine", "engine")


async def engine_leads(since: str | None = None, asin: str | None = None, limit: int = 2000, offset: int = 0) -> dict:
    """Leads for the scoring / buy qty jobs, oldest first, paginated."""
    w, a = [], []
    if since:
        w.append("l.lead_date >= %s"); a.append(_date(since))
    if asin:
        w.append("upper(l.asin) = upper(%s)"); a.append(asin.strip())
    where = ("WHERE " + " AND ".join(w)) if w else ""
    limit = max(1, min(int(limit), 5000)); offset = max(0, int(offset))
    async with db.pool.connection() as conn:
        cur = await conn.execute(
            f"""SELECT l.id, l.lead_date AS date, l.created_at, l.asin, l.cost,
                       array_to_string(l.stores, '; ') AS store, l.stores, l.store_link,
                       array_to_string(l.brands, '; ') AS brand, l.brands, l.qty_ordered, l.buy_qty,
                       l.lead_score_band, l.lead_score_roi AS lead_score_pred_roi, l.claude_buy_qty
                FROM leads l {where}
                ORDER BY l.lead_date ASC NULLS FIRST, l.created_at ASC, l.id
                LIMIT %s OFFSET %s""",
            a + [limit + 1, offset],
        )
        rows = [jsonable(dict(r)) for r in await cur.fetchall()]
        cur = await conn.execute(f"SELECT count(*) n FROM leads l {where}", a)
        total = (await cur.fetchone())["n"]
    more = len(rows) > limit
    rows = rows[:limit]
    return {"leads": rows, "total": total, "offset": offset, "limit": limit,
            "next_offset": offset + limit if more else None}


async def engine_update(updates: list[dict]) -> dict:
    """Write scoring / buy qty results. Only the engine fields are accepted; audited as source 'engine'."""
    if not isinstance(updates, list) or not updates:
        raise LedgerError("updates must be a non-empty list")
    if len(updates) > 200:
        raise LedgerError("At most 200 updates per call")
    changes = []
    for u in updates:
        if not isinstance(u, dict) or not u.get("id"):
            raise LedgerError("Each update needs an id")
        bad = set(u) - set(ENGINE_FIELDS) - {"id"}
        if bad:
            raise LedgerError(f"Fields not allowed here: {', '.join(sorted(bad))}")
        ch = {"id": u["id"]}
        for k, col in ENGINE_FIELDS.items():
            if k in u:
                ch[col] = u[k]
        if len(ch) == 1:
            raise LedgerError(f"Update for {u['id']} has no fields")
        changes.append(ch)
    # A lead deleted while it was being scored is skipped, not an error (Nick, Nov 11 2026: it turned the System map's Lead Score dot red).
    async with db.pool.connection() as conn:
        cur = await conn.execute("SELECT id::text FROM leads WHERE id::text = ANY(%s)", ([str(c["id"]) for c in changes],))
        exist = {r["id"] for r in await cur.fetchall()}
    skipped = [c["id"] for c in changes if str(c["id"]) not in exist]
    changes = [c for c in changes if str(c["id"]) in exist]
    if not changes:
        return {"updated": 0, "ids": [], "skipped_deleted": skipped}
    touched = await update_leads(ENGINE_ACTOR, changes)
    scored = [c["id"] for c in changes if {"lead_score_band", "lead_score_roi", "lead_score_notes"} & set(c)]
    if scored:   # a re-score with the same result still counts as scored today
        async with db.pool.connection() as conn:
            await conn.execute("UPDATE leads SET lead_score_at=now() WHERE id = ANY(%s::uuid[])", (scored,))
            await conn.commit()
    return {"updated": len(touched), "ids": touched, "skipped_deleted": skipped}


# ---------------------------------------------------------------- lead sets (split sets grouped by hand; Nick, Nov 2 2026)

async def group_leads(actor: Actor, ids: list[str], name: str | None = None) -> dict:
    """Put these leads in one set. Leads already in other sets move into it; sets left with fewer than 2 leads are removed."""
    ids = list(dict.fromkeys(str(i) for i in ids or []))
    if len(ids) < 2:
        raise LedgerError("Pick at least 2 leads to group as a set")
    name = (name or "").strip()[:120] or None
    async with db.pool.connection() as conn:
        async with conn.transaction():
            cur = await conn.execute("SELECT id, set_id FROM leads WHERE id = ANY(%s::uuid[])", (ids,))
            found = await cur.fetchall()
            if len(found) != len(ids):
                raise LedgerError("Some of those leads no longer exist")
            old_sets = {r["set_id"] for r in found if r["set_id"]}
            # reuse an existing set if every lead already belongs to the same one; otherwise make a new set
            cur = await conn.execute("INSERT INTO lead_sets (name, created_by) VALUES (%s,%s) RETURNING id", (name, actor.user_id))
            sid = (await cur.fetchone())["id"]
            await conn.execute("UPDATE leads SET set_id=%s, updated_at=now() WHERE id = ANY(%s::uuid[])", (sid, ids))
            await _tidy_sets(conn, old_sets)
            await _audit(conn, actor, "group", "lead_set", str(sid), None, None, {"leads": ids, "name": name})
            cur = await conn.execute("SELECT id FROM leads WHERE set_id = ANY(%s::uuid[])", (list(old_sets) + [sid],))
            touched = [str(r["id"]) for r in await cur.fetchall()]
            await _notify(conn, "upsert", touched, actor.label, actor.source)
    return {"set_id": str(sid), "name": name, "leads": len(ids)}


async def ungroup_leads(actor: Actor, ids: list[str]) -> dict:
    """Take these leads out of their sets. A set left with fewer than 2 leads is removed."""
    ids = list(dict.fromkeys(str(i) for i in ids or []))
    if not ids:
        raise LedgerError("Pick the leads to take out of their set")
    async with db.pool.connection() as conn:
        async with conn.transaction():
            cur = await conn.execute("SELECT DISTINCT set_id FROM leads WHERE id = ANY(%s::uuid[]) AND set_id IS NOT NULL", (ids,))
            sets = {r["set_id"] for r in await cur.fetchall()}
            cur = await conn.execute("SELECT id FROM leads WHERE set_id = ANY(%s::uuid[])", (list(sets),))
            touched = [str(r["id"]) for r in await cur.fetchall()]
            await conn.execute("UPDATE leads SET set_id=NULL, updated_at=now() WHERE id = ANY(%s::uuid[])", (ids,))
            await _tidy_sets(conn, sets)
            for sid in sets:
                await _audit(conn, actor, "ungroup", "lead_set", str(sid), None, {"leads": ids}, None)
            if touched:
                await _notify(conn, "upsert", touched, actor.label, actor.source)
    return {"ungrouped": len(ids), "sets": len(sets)}


async def ungroup_set(actor: Actor, set_id: str) -> dict:
    async with db.pool.connection() as conn:
        cur = await conn.execute("SELECT id FROM leads WHERE set_id=%s", (set_id,))
        ids = [str(r["id"]) for r in await cur.fetchall()]
    if not ids:
        raise LedgerError("That set no longer exists")
    return await ungroup_leads(actor, ids)


async def rename_set(actor: Actor, set_id: str, name: str | None) -> dict:
    name = (name or "").strip()[:120] or None
    async with db.pool.connection() as conn:
        async with conn.transaction():
            cur = await conn.execute("UPDATE lead_sets SET name=%s WHERE id=%s RETURNING id", (name, set_id))
            if not await cur.fetchone():
                raise LedgerError("That set no longer exists")
            await _audit(conn, actor, "rename", "lead_set", str(set_id), None, None, {"name": name})
            cur = await conn.execute("SELECT id FROM leads WHERE set_id=%s", (set_id,))
            await _notify(conn, "upsert", [str(r["id"]) for r in await cur.fetchall()], actor.label, actor.source)
    return {"set_id": str(set_id), "name": name}


async def _tidy_sets(conn, set_ids) -> None:
    """Remove sets that have fewer than 2 leads left."""
    set_ids = [s for s in set_ids if s]
    if not set_ids:
        return
    await conn.execute("UPDATE leads SET set_id=NULL WHERE set_id IN (SELECT set_id FROM leads WHERE set_id = ANY(%s::uuid[]) "
                       "GROUP BY set_id HAVING count(*) < 2)", (set_ids,))
    await conn.execute("DELETE FROM lead_sets s WHERE s.id = ANY(%s::uuid[]) AND NOT EXISTS (SELECT 1 FROM leads l WHERE l.set_id = s.id)", (set_ids,))

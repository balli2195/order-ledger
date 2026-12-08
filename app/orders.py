"""Order and line-item data access. Every write is audited and broadcast live."""
from __future__ import annotations

import json
import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterable

from . import db

ORDER_FIELDS = ("order_date", "store", "email", "order_total", "order_ref", "notes")
ITEM_FIELDS = ("asin", "product_title", "shade", "set_type", "qty_ordered", "cost_per_unit")
# Typed set types are saved with the standard spelling ("single" -> "Single")
SET_TYPE_NAMES = {n.lower(): n for n in ("Single", "Split set", "2-pack", "3-pack", "4-pack", "5-pack", "Bundle")}


class LedgerError(ValueError):
    """A problem with the caller's input; safe to show to the user."""


# ---------------------------------------------------------------- helpers

def jsonable(v: Any) -> Any:
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, dict):
        return {k: jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [jsonable(x) for x in v]
    if hasattr(v, "hex") and type(v).__name__ == "UUID":
        return str(v)
    return v


def _blank(v: Any) -> bool:
    return v is None or (isinstance(v, str) and v.strip() == "")


def _money(v: Any, field: str, places: int = 2) -> Decimal | None:
    if _blank(v):
        return None
    try:
        d = Decimal(str(v).replace("$", "").replace(",", "").strip())
    except Exception:
        raise LedgerError(f"{field} must be a number (got {v!r})")
    return d.quantize(Decimal(1).scaleb(-places))


def _date(v: Any) -> date:
    if isinstance(v, date):
        return v
    s = str(v or "").strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    raise LedgerError(f"order_date must be a date like 2026-10-29 (got {v!r})")


def _text(v: Any) -> str | None:
    if v is None:
        return None
    s = str(v).strip()
    return s or None


ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")


def clean_order(data: dict, partial: bool) -> dict:
    out: dict[str, Any] = {}
    for k in ORDER_FIELDS:
        if k not in data:
            continue
        v = data[k]
        if k == "order_date":
            out[k] = _date(v)
        elif k == "order_total":
            out[k] = _money(v, "order_total")
        elif k == "store":
            s = _text(v)
            if not s:
                raise LedgerError("store can't be blank")
            out[k] = s
        else:
            out[k] = _text(v)
    if not partial:
        if "order_date" not in out:
            raise LedgerError("order_date is required")
        if "store" not in out:
            raise LedgerError("store is required")
    return out


def clean_item(data: dict, partial: bool, strict: bool = True) -> dict:
    out: dict[str, Any] = {}
    for k in ITEM_FIELDS:
        if k not in data:
            continue
        v = data[k]
        if k == "asin":
            s = _text(v)
            if s:
                s = s.upper()
                if strict and not ASIN_RE.match(s):
                    raise LedgerError(f"ASIN should be 10 letters/digits (got {v!r})")
            out[k] = s
        elif k == "qty_ordered":
            try:
                q = int(Decimal(str(v))) if not _blank(v) else 1
            except Exception:
                raise LedgerError(f"qty_ordered must be a whole number (got {v!r})")
            if q < 0:
                raise LedgerError("qty_ordered can't be negative")
            out[k] = q
        elif k == "cost_per_unit":
            out[k] = _money(v, "cost_per_unit", places=4)
        elif k == "set_type":
            t = _text(v)
            out[k] = SET_TYPE_NAMES.get(t.lower(), t) if t else t
        else:
            out[k] = _text(v)
    if not partial and "qty_ordered" not in out:
        out["qty_ordered"] = 1
    return out


CONFIRM_FROM = "2026-10-01"   # confirmation emails are checked for orders from Oct 1, 2026 on (Nick, Nov 3)
_REF_OK = r"^[A-Za-z0-9-]{5,}$"


async def confirm_queue(limit: int = 200, recheck_days: int = 14) -> list[dict]:
    """Orders whose confirmation email hasn't been found yet: never checked, or not found and placed in the last
    `recheck_days` days (checked again at most every 6 hours, in case the email came late)."""
    async with db.pool.connection() as conn:
        cur = await conn.execute(
            f"""SELECT o.id, o.order_date, o.store, o.email, btrim(o.order_ref) AS order_ref, o.order_total, o.confirm_checked_at
                  FROM orders o
                 WHERE o.order_date >= %s AND btrim(COALESCE(o.order_ref, '')) ~ %s
                   AND (o.confirm_checked_at IS NULL
                        OR (o.confirm_found IS NOT TRUE AND o.order_date >= current_date - %s AND o.confirm_checked_at < now() - interval '6 hours'))
                 ORDER BY o.confirm_checked_at NULLS FIRST, o.order_date DESC LIMIT %s""",
            (CONFIRM_FROM, _REF_OK, recheck_days, limit))
        return [jsonable(dict(r)) for r in await cur.fetchall()]


async def save_confirmations(results: list) -> dict:
    """[{id, found, mailbox, subject, sender, date, link, canceled}] from the scheduled mailbox check.
    A canceled order takes its units back off the matching leads (undo_canceled)."""
    n = found = 0
    undone = []
    async with db.pool.connection() as conn:
        async with conn.transaction():
            for r in results or []:
                info = {k: str(r[k])[:300] for k in ("mailbox", "subject", "sender", "date", "link", "canceled") if r.get(k)}
                cur = await conn.execute(
                    "UPDATE orders SET confirm_found=%s, confirm_checked_at=now(), confirm_info=%s WHERE id=%s",
                    (bool(r.get("found")), json.dumps(info) if info else None, r.get("id")))
                n += cur.rowcount
                found += 1 if r.get("found") and cur.rowcount else 0
                if cur.rowcount and info.get("canceled"):
                    undone += await undo_canceled(conn, r.get("id"), info["canceled"])
            if any(x.get("canceled") for x in results or []):
                from .tasks import prepos_cancel_tasks   # canceled units already at PrepOS -> a task to remove them by hand
                await prepos_cancel_tasks(conn)
            if n:
                await conn.execute("SELECT pg_notify('ledger', %s)", (json.dumps({"op": "reload", "src": "confirm"}),))
    return {"saved": n, "found": found, "leads_undone": undone}


async def undo_canceled(conn, order_id, reason: str) -> list[dict]:
    """Take a canceled order's units back off its leads' Ordered (Left to buy goes back up), once per order item.
    The lead is the item's own lead, else the latest lead of that ASIN dated up to 21 days before the order
    (same store first) that still has units ordered."""
    actor = Actor(None, "Claude engine", "engine")
    cur = await conn.execute(
        "SELECT i.id, i.asin, i.qty_ordered, i.lead_id, o.store, o.order_ref, o.order_date FROM order_items i JOIN orders o ON o.id=i.order_id "
        "WHERE i.order_id=%s AND NOT EXISTS (SELECT 1 FROM lead_cancellations c WHERE c.item_id=i.id)", (order_id,))
    out = []
    for it in await cur.fetchall():
        qty = int(it["qty_ordered"] or 0)
        lead = None
        if it["lead_id"]:
            c2 = await conn.execute("SELECT id, qty_ordered FROM leads WHERE id=%s", (it["lead_id"],))
            lead = await c2.fetchone()
        elif it["asin"]:
            c2 = await conn.execute(
                """SELECT l.id, l.qty_ordered FROM leads l
                    WHERE upper(btrim(l.asin)) = upper(btrim(%s)) AND COALESCE(l.qty_ordered, 0) > 0
                      AND l.lead_date BETWEEN %s::date - 21 AND %s::date
                    ORDER BY (EXISTS (SELECT 1 FROM unnest(l.stores) s
                                      WHERE regexp_replace(lower(s), '[^a-z0-9]', '', 'g') = regexp_replace(lower(%s), '[^a-z0-9]', '', 'g'))) DESC,
                             l.lead_date DESC, l.created_at DESC LIMIT 1""",
                (it["asin"], it["order_date"], it["order_date"], it["store"]))
            lead = await c2.fetchone()
        take = min(qty, int(lead["qty_ordered"] or 0)) if lead else 0
        await conn.execute(
            "INSERT INTO lead_cancellations (item_id, order_id, lead_id, asin, qty, store, order_ref, order_date, reason) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            (it["id"], order_id, lead["id"] if lead else None, it["asin"], take, it["store"], it["order_ref"], it["order_date"], reason[:300]))
        if lead and take:
            await _bump_lead(conn, actor, lead["id"], -take)
            if it["lead_id"]:   # so deleting the canceled order later doesn't take the units off a second time
                await conn.execute("UPDATE order_items SET lead_id=NULL WHERE id=%s", (it["id"],))
        out.append({"item": str(it["id"]), "asin": it["asin"], "lead": str(lead["id"]) if lead else None, "units": take})
    return out


async def _notify(conn, op: str, order_id: Any, by: str | None, source: str) -> None:
    payload = json.dumps({"op": op, "id": str(order_id), "by": by, "src": source})
    await conn.execute("SELECT pg_notify('ledger', %s)", (payload,))


async def _audit(conn, actor: "Actor", action: str, entity: str, entity_id, order_id, before, after) -> None:
    await conn.execute(
        "INSERT INTO audit_log (user_id, source, action, entity, entity_id, order_id, before, after) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            actor.user_id,
            actor.source,
            action,
            entity,
            entity_id,
            order_id,
            json.dumps(jsonable(before)) if before is not None else None,
            json.dumps(jsonable(after)) if after is not None else None,
        ),
    )


class Actor:
    def __init__(self, user_id: int | None, label: str | None, source: str):
        self.user_id = user_id
        self.label = label
        self.source = source  # 'web' | 'chat' | 'import' | 'api'


# ---------------------------------------------------------------- reads

SUMMARY_SQL = """
SELECT o.id, o.order_date, o.store, o.email, o.order_total, o.order_ref, o.notes,
       o.created_at, o.updated_at,
       (SELECT COALESCE(NULLIF(u.name, ''), u.email) FROM users u WHERE u.id = o.created_by) AS placed_by,
       o.confirm_found, o.confirm_checked_at, o.confirm_info,
       COALESCE(SUM(i.qty_ordered * COALESCE(i.cost_per_unit, 0)), 0)::numeric(14,2) AS items_total,
       COALESCE(SUM(i.qty_ordered), 0)::int AS units,
       COUNT(i.id)::int AS item_count,
       array_remove(ARRAY[
         CASE WHEN bool_or(i.asin IS NULL OR btrim(i.asin) = '') THEN 'ASIN' END,
         CASE WHEN bool_or(i.product_title IS NULL OR btrim(i.product_title) = '') THEN 'Product title' END,
         CASE WHEN bool_or(i.cost_per_unit IS NULL) THEN 'Cost per unit' END,
         CASE WHEN bool_or(i.set_type IS NULL OR btrim(i.set_type) = '') THEN 'Set type' END,
         CASE WHEN bool_or(i.shade IS NULL OR btrim(i.shade) = '') THEN 'Shade' END,
         CASE WHEN bool_or(i.qty_ordered < 1) THEN 'Qty ordered' END
       ], NULL) AS gaps,
       string_agg(DISTINCT upper(i.asin), ' ') AS asins,
       -- the order's item lines, for the Orders page search (ASIN / title / shade) and the matching-items line under each hit
       COALESCE(json_agg(json_build_array(upper(btrim(i.asin)), i.product_title, i.shade, i.qty_ordered, i.cost_per_unit)
                ORDER BY i.created_at, i.id) FILTER (WHERE i.id IS NOT NULL), '[]'::json) AS lines
FROM orders o
LEFT JOIN order_items i ON i.order_id = o.id
{where}
GROUP BY o.id
ORDER BY o.order_date DESC, o.created_at DESC
{limit}
"""


def decorate(row: dict) -> dict:
    r = jsonable(dict(row))
    items_total = r.get("items_total") or 0.0
    total = r.get("order_total") or 0.0
    tolerance = (r.get("units") or 0) * 0.01
    r["discrepancy"] = abs(items_total - total) > tolerance + 1e-9
    if not r.get("item_count"):
        r["missing"] = ["No items"]
    else:
        r["missing"] = r.get("gaps") or []
    r.pop("gaps", None)
    return r


async def list_orders(
    *,
    query: str | None = None,
    store: str | None = None,
    date_from: Any = None,
    date_to: Any = None,
    asin: str | None = None,
    order_ref: str | None = None,
    problem: str | None = None,
    limit: int | None = None,
) -> list[dict]:
    where, args = [], []
    if store:
        where.append("o.store ILIKE %s")
        args.append(f"%{store.strip()}%")
    if date_from:
        where.append("o.order_date >= %s")
        args.append(_date(date_from))
    if date_to:
        where.append("o.order_date <= %s")
        args.append(_date(date_to))
    if order_ref:
        where.append("o.order_ref ILIKE %s")
        args.append(f"%{order_ref.strip()}%")
    if asin:
        where.append("EXISTS (SELECT 1 FROM order_items x WHERE x.order_id=o.id AND upper(x.asin)=upper(%s))")
        args.append(asin.strip())
    if query:
        q = f"%{query.strip()}%"
        where.append(
            "(o.store ILIKE %s OR o.email ILIKE %s OR o.order_ref ILIKE %s OR o.notes ILIKE %s OR "
            "EXISTS (SELECT 1 FROM order_items x WHERE x.order_id=o.id AND "
            "(x.asin ILIKE %s OR x.product_title ILIKE %s OR x.shade ILIKE %s)))"
        )
        args += [q] * 7
    sql = SUMMARY_SQL.format(
        where=("WHERE " + " AND ".join(where)) if where else "",
        limit="",
    )
    async with db.pool.connection() as conn:
        cur = await conn.execute(sql, args)
        rows = [decorate(r) for r in await cur.fetchall()]
    if problem == "discrepancy":
        rows = [r for r in rows if r["discrepancy"]]
    elif problem == "missing":
        rows = [r for r in rows if r["missing"]]
    elif problem == "any":
        rows = [r for r in rows if r["discrepancy"] or r["missing"]]
    if limit:
        rows = rows[:limit]
    return rows


async def order_summary(conn, order_id) -> dict | None:
    cur = await conn.execute(SUMMARY_SQL.format(where="WHERE o.id = %s", limit=""), (order_id,))
    r = await cur.fetchone()
    return decorate(r) if r else None


async def get_order(order_id=None, order_ref: str | None = None) -> dict | None:
    async with db.pool.connection() as conn:
        if order_id is None and order_ref:
            cur = await conn.execute(
                "SELECT id FROM orders WHERE lower(order_ref)=lower(%s) ORDER BY order_date DESC LIMIT 2",
                (order_ref.strip(),),
            )
            found = await cur.fetchall()
            if not found:
                return None
            if len(found) > 1:
                raise LedgerError(f"More than one order has order ID {order_ref!r}; use the internal id")
            order_id = found[0]["id"]
        try:
            o = await order_summary(conn, order_id)
        except Exception as e:  # bad uuid
            if "uuid" in str(e).lower():
                raise LedgerError(f"{order_id!r} isn't a valid internal order id")
            raise
        if not o:
            return None
        cur = await conn.execute(
            "SELECT i.id, i.asin, i.product_title, i.shade, i.set_type, i.qty_ordered, i.cost_per_unit, i.lead_id, i.created_at, i.updated_at, "
            "ps.send_day AS prepos_sent "
            "FROM order_items i LEFT JOIN prepos_sent_items s ON s.item_id = i.id LEFT JOIN prepos_sends ps ON ps.id = s.send_id "
            "WHERE i.order_id=%s ORDER BY i.created_at, i.id",
            (order_id,),
        )
        o["items"] = [jsonable(dict(r)) for r in await cur.fetchall()]
    return o


async def suggestions() -> dict:
    async with db.pool.connection() as conn:
        out = {}
        for key, sql in {
            "stores": "SELECT store v, count(*) c FROM orders GROUP BY store ORDER BY c DESC LIMIT 300",
            "emails": "SELECT email v, count(*) c FROM orders WHERE email IS NOT NULL GROUP BY email ORDER BY c DESC LIMIT 50",
            "set_types": "SELECT name v FROM set_types ORDER BY position, name",
        }.items():
            cur = await conn.execute(sql)
            out[key] = [r["v"] for r in await cur.fetchall()]
        out["daily_target"], out["daily_targets"] = await _daily_targets(conn)
    return out


async def _daily_targets(conn) -> tuple[float, dict]:
    """(default, {"YYYY-MM": amount}). A month Nick edited has its own amount; every other month uses the default
    (Nick, Dec 8, 2026: an edit only changes that month)."""
    cur = await conn.execute("SELECT key, value FROM settings WHERE key IN ('daily_target', 'daily_targets')")
    v = {r["key"]: r["value"] for r in await cur.fetchall()}
    return float(v.get("daily_target", 6800.0)), {k: float(x) for k, x in (v.get("daily_targets") or {}).items()}


async def monthly_spend(months: int = 6) -> list[dict]:
    import calendar

    async with db.pool.connection() as conn:
        default, by_month = await _daily_targets(conn)
        cur = await conn.execute(
            "SELECT to_char(order_date,'YYYY-MM') m, COALESCE(SUM(order_total),0) s, COUNT(*) n "
            "FROM orders GROUP BY 1 ORDER BY 1 DESC LIMIT %s",
            (months,),
        )
        rows = await cur.fetchall()
    today = date.today()
    out = []
    for row in rows:
        y, m = map(int, row["m"].split("-"))
        dim = calendar.monthrange(y, m)[1]
        if (y, m) == (today.year, today.month):
            days = today.day
        elif (y, m) > (today.year, today.month):
            days = 0
        else:
            days = dim
        spent = float(row["s"])
        target = by_month.get(row["m"], default)
        out.append(
            {
                "month": row["m"],
                "orders": row["n"],
                "spent": round(spent, 2),
                "days_counted": days,
                "target": round(target * days, 2),
                "need_to_spend": round(target * days - spent, 2),
            }
        )
    return out


# ---------------------------------------------------------------- writes

async def create_order(actor: Actor, data: dict, items: Iterable[dict] = ()) -> dict:
    fields = clean_order(data, partial=False)
    items = list(items)
    clean_items = [clean_item(i, partial=False) for i in items]
    lead_ids = [i.get("lead_id") if isinstance(i, dict) else None for i in items]
    async with db.pool.connection() as conn:
        async with conn.transaction():
            cols = list(fields) + ["created_by", "updated_by"]
            vals = list(fields.values()) + [actor.user_id, actor.user_id]
            cur = await conn.execute(
                f"INSERT INTO orders ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) RETURNING *",
                vals,
            )
            order = await cur.fetchone()
            oid = order["id"]
            await _audit(conn, actor, "create", "order", oid, oid, None, order)
            for it, lid in zip(clean_items, lead_ids):
                await _insert_item(conn, actor, oid, it, lid)
            await _notify(conn, "upsert", oid, actor.label, actor.source)
    return await get_order(oid)


async def duplicate_order(actor: Actor, order_id, count: int) -> list[str]:
    """Make `count` copies of an order: date, store, email, order total and all items. Order ID and notes start blank."""
    try:
        count = int(count)
    except Exception:
        raise LedgerError("How many copies? Give a whole number")
    if not 1 <= count <= 50:
        raise LedgerError("Make between 1 and 50 copies at a time")
    src = await get_order(order_id)
    if not src:
        raise LedgerError("Order not found")
    keep = ("asin", "product_title", "shade", "set_type", "qty_ordered", "cost_per_unit")
    items = [({k: i.get(k) for k in keep}, i.get("lead_id")) for i in src.get("items") or []]
    new_ids = []
    async with db.pool.connection() as conn:
        async with conn.transaction():
            for _ in range(count):
                cur = await conn.execute(
                    "INSERT INTO orders (order_date, store, email, order_total, created_by, updated_by) "
                    "VALUES (%s,%s,%s,%s,%s,%s) RETURNING *",
                    (src["order_date"], src["store"], src.get("email"), src.get("order_total"), actor.user_id, actor.user_id),
                )
                order = await cur.fetchone()
                oid = order["id"]
                await _audit(conn, actor, "create", "order", oid, oid, None, dict(order, duplicated_from=src.get("order_ref") or str(src["id"])))
                for it, lid in items:
                    await _insert_item(conn, actor, oid, it, lid)
                await _notify(conn, "upsert", oid, actor.label, actor.source)
                new_ids.append(str(oid))
    return new_ids


async def update_order(actor: Actor, order_id, data: dict) -> dict:
    fields = clean_order(data, partial=True)
    if not fields:
        raise LedgerError("Nothing to change")
    async with db.pool.connection() as conn:
        async with conn.transaction():
            cur = await conn.execute("SELECT * FROM orders WHERE id=%s FOR UPDATE", (order_id,))
            before = await cur.fetchone()
            if not before:
                raise LedgerError("Order not found")
            sets = ", ".join(f"{k}=%s" for k in fields)
            cur = await conn.execute(
                f"UPDATE orders SET {sets}, updated_at=now(), updated_by=%s WHERE id=%s RETURNING *",
                list(fields.values()) + [actor.user_id, order_id],
            )
            after = await cur.fetchone()
            await _audit(conn, actor, "update", "order", order_id, order_id,
                         {k: before[k] for k in fields}, {k: after[k] for k in fields})
            await _notify(conn, "upsert", order_id, actor.label, actor.source)
    return await get_order(order_id)


async def delete_order(actor: Actor, order_id) -> dict:
    async with db.pool.connection() as conn:
        async with conn.transaction():
            cur = await conn.execute("SELECT * FROM orders WHERE id=%s FOR UPDATE", (order_id,))
            before = await cur.fetchone()
            if not before:
                raise LedgerError("Order not found")
            cur = await conn.execute("SELECT * FROM order_items WHERE order_id=%s", (order_id,))
            items = await cur.fetchall()
            await conn.execute("DELETE FROM orders WHERE id=%s", (order_id,))
            await _audit(conn, actor, "delete", "order", order_id, order_id,
                         {"order": before, "items": items}, None)
            for it in items:
                await _bump_lead(conn, actor, it.get("lead_id"), -(it["qty_ordered"] or 0))
            await _notify(conn, "delete", order_id, actor.label, actor.source)
    return jsonable({"deleted": str(order_id), "store": before["store"], "order_ref": before["order_ref"],
                     "items_removed": len(items)})


UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


async def _bump_lead(conn, actor: Actor, lead_id, delta: int) -> None:
    """Keep a lead's Ordered in step with the order items made from it (Nick, Oct 30 2026)."""
    if not lead_id or not delta:
        return
    cur = await conn.execute("SELECT id, qty_ordered FROM leads WHERE id=%s FOR UPDATE", (lead_id,))
    r = await cur.fetchone()
    if not r:
        return
    new = max((r["qty_ordered"] or 0) + delta, 0) or None
    await conn.execute(
        "UPDATE leads SET qty_ordered=%s, updated_at=now(), "
        "local_edits = CASE WHEN 'qty_ordered' = ANY(local_edits) THEN local_edits ELSE array_append(local_edits, 'qty_ordered') END "
        "WHERE id=%s", (new, lead_id))
    await _audit(conn, actor, "update", "lead", lead_id, None, {"qty_ordered": r["qty_ordered"]}, {"qty_ordered": new})
    await conn.execute("SELECT pg_notify('ledger', %s)", (json.dumps(
        {"t": "lead", "op": "upsert", "ids": [str(lead_id)], "by": actor.label, "src": actor.source}),))


async def _match_lead(conn, order_id, asin) -> str | None:
    """The lead an item without a lead belongs to (Nov 4 2026: items added on the Orders page or by chat didn't count
    toward the lead's Ordered): same ASIN, a Buy qty, lead date in the 21 days up to the order date; prefers the
    order's store, then leads with units still left to buy, then the newest."""
    if not asin:
        return None
    cur = await conn.execute(
        """SELECT l.id FROM leads l, orders o
            WHERE o.id = %s AND upper(btrim(l.asin)) = upper(btrim(%s)) AND COALESCE(l.buy_qty, 0) > 0
              AND l.lead_date BETWEEN o.order_date - 21 AND o.order_date
            ORDER BY (EXISTS (SELECT 1 FROM unnest(l.stores) s
                              WHERE regexp_replace(lower(s), '[^a-z0-9]', '', 'g') = regexp_replace(lower(o.store), '[^a-z0-9]', '', 'g'))) DESC,
                     (COALESCE(l.qty_ordered, 0) < l.buy_qty) DESC, l.lead_date DESC, l.created_at DESC LIMIT 1""",
        (order_id, asin))
    r = await cur.fetchone()
    return str(r["id"]) if r else None


async def _insert_item(conn, actor: Actor, order_id, it: dict, lead_id=None) -> dict:
    it = dict(it)
    if lead_id and UUID_RE.match(str(lead_id)):
        cur = await conn.execute("SELECT 1 FROM leads WHERE id=%s", (str(lead_id),))
        if await cur.fetchone():
            it["lead_id"] = str(lead_id)
    if not it.get("lead_id"):
        lid = await _match_lead(conn, order_id, it.get("asin"))
        if lid:
            it["lead_id"] = lid
    cols = ["order_id"] + list(it)
    cur = await conn.execute(
        f"INSERT INTO order_items ({', '.join(cols)}, created_at) VALUES ({', '.join(['%s'] * len(cols))}, clock_timestamp()) RETURNING *",  # lines keep the order they were added in
        [order_id] + list(it.values()),
    )
    row = await cur.fetchone()
    await _audit(conn, actor, "create", "item", row["id"], order_id, None, row)
    await _bump_lead(conn, actor, row.get("lead_id"), row["qty_ordered"] or 0)
    return row


async def _touch(conn, actor: Actor, order_id) -> None:
    await conn.execute("UPDATE orders SET updated_at=now(), updated_by=%s WHERE id=%s", (actor.user_id, order_id))


async def add_items(actor: Actor, order_id, items: Iterable[dict]) -> dict:
    items = list(items)
    clean_items = [clean_item(i, partial=False) for i in items]
    lead_ids = [i.get("lead_id") if isinstance(i, dict) else None for i in items]
    if not clean_items:
        raise LedgerError("No items given")
    async with db.pool.connection() as conn:
        async with conn.transaction():
            cur = await conn.execute("SELECT id FROM orders WHERE id=%s FOR UPDATE", (order_id,))
            if not await cur.fetchone():
                raise LedgerError("Order not found")
            for it, lid in zip(clean_items, lead_ids):
                await _insert_item(conn, actor, order_id, it, lid)
            await _touch(conn, actor, order_id)
            await _notify(conn, "upsert", order_id, actor.label, actor.source)
    return await get_order(order_id)


async def update_items(actor: Actor, changes: list[dict]) -> list[str]:
    """changes: [{"id": item_id, ...fields}]. Returns the affected order ids."""
    touched: set = set()
    async with db.pool.connection() as conn:
        async with conn.transaction():
            for ch in changes:
                item_id = ch.get("id")
                fields = clean_item({k: v for k, v in ch.items() if k != "id"}, partial=True)
                if not item_id or not fields:
                    raise LedgerError("Each change needs an item id and at least one field")
                cur = await conn.execute("SELECT * FROM order_items WHERE id=%s FOR UPDATE", (item_id,))
                before = await cur.fetchone()
                if not before:
                    raise LedgerError(f"Item {item_id} not found")
                sets = ", ".join(f"{k}=%s" for k in fields)
                cur = await conn.execute(
                    f"UPDATE order_items SET {sets}, updated_at=now() WHERE id=%s RETURNING *",
                    list(fields.values()) + [item_id],
                )
                after = await cur.fetchone()
                await _audit(conn, actor, "update", "item", item_id, before["order_id"],
                             {k: before[k] for k in fields}, {k: after[k] for k in fields})
                if "qty_ordered" in fields:
                    await _bump_lead(conn, actor, before.get("lead_id"), (after["qty_ordered"] or 0) - (before["qty_ordered"] or 0))
                if not after.get("lead_id") and "asin" in fields:   # an ASIN filled in later: link the item to its lead
                    lid = await _match_lead(conn, before["order_id"], after.get("asin"))
                    if lid:
                        await conn.execute("UPDATE order_items SET lead_id=%s WHERE id=%s", (lid, item_id))
                        await _bump_lead(conn, actor, lid, after["qty_ordered"] or 0)
                touched.add(before["order_id"])
            for oid in touched:
                await _touch(conn, actor, oid)
                await _notify(conn, "upsert", oid, actor.label, actor.source)
    return [str(o) for o in touched]


async def delete_items(actor: Actor, item_ids: list) -> list[str]:
    touched: set = set()
    async with db.pool.connection() as conn:
        async with conn.transaction():
            for item_id in item_ids:
                cur = await conn.execute("DELETE FROM order_items WHERE id=%s RETURNING *", (item_id,))
                before = await cur.fetchone()
                if not before:
                    raise LedgerError(f"Item {item_id} not found")
                await _audit(conn, actor, "delete", "item", item_id, before["order_id"], before, None)
                touched.add(before["order_id"])
                await _bump_lead(conn, actor, before.get("lead_id"), -(before["qty_ordered"] or 0))
            for oid in touched:
                await _touch(conn, actor, oid)
                await _notify(conn, "upsert", oid, actor.label, actor.source)
    return [str(o) for o in touched]


async def set_daily_target(actor: Actor, amount: float, month: str | None = None) -> str:
    """Set one month's daily target ("YYYY-MM", default this month). Other months keep theirs."""
    import math
    from zoneinfo import ZoneInfo

    month = month or datetime.now(ZoneInfo("America/Chicago")).strftime("%Y-%m")
    if not re.fullmatch(r"20\d\d-(0[1-9]|1[0-2])", str(month)):
        raise LedgerError("month must look like 2026-12")
    amount = float(amount)
    if not math.isfinite(amount) or amount < 0:
        raise LedgerError("Enter a number, 0 or more")
    async with db.pool.connection() as conn:
        async with conn.transaction():
            await conn.execute(
                "INSERT INTO settings (key, value) VALUES ('daily_targets', %s) "
                "ON CONFLICT (key) DO UPDATE SET value=settings.value || EXCLUDED.value",
                (json.dumps({month: amount}),),
            )
            await _audit(conn, actor, "update", "setting", None, None, None, {"daily_target": amount, "month": month})
            await conn.execute("SELECT pg_notify('ledger', %s)", (json.dumps({"op": "settings"}),))
    return month


async def recent_changes(limit: int = 50, order_id=None, entity_id=None) -> list[dict]:
    where, args = "", []
    if order_id:
        where, args = "WHERE a.order_id=%s", [order_id]
    elif entity_id:
        where, args = "WHERE a.entity_id=%s", [entity_id]
    async with db.pool.connection() as conn:
        cur = await conn.execute(
            f"SELECT a.id, a.at, a.source, a.action, a.entity, a.entity_id, a.order_id, a.before, a.after, "
            f"(SELECT COALESCE(ld.asin, '') FROM leads ld WHERE a.entity='lead' AND ld.id=a.entity_id) AS lead_asin, "
            f"COALESCE(NULLIF(u.name,''), u.email, CASE WHEN a.source='engine' THEN 'Claude engine' END) AS who, o.store, o.order_ref "
            f"FROM audit_log a LEFT JOIN users u ON u.id=a.user_id LEFT JOIN orders o ON o.id=a.order_id "
            f"{where} ORDER BY a.id DESC LIMIT %s",
            args + [limit],
        )
        return [jsonable(dict(r)) for r in await cur.fetchall()]


async def run_readonly_sql(sql: str, max_rows: int = 500) -> dict:
    stripped = sql.strip().rstrip(";")
    if ";" in stripped:
        raise LedgerError("One statement at a time")
    if not re.match(r"^\s*(select|with|explain)\b", stripped, re.I):
        raise LedgerError("Only SELECT / WITH queries are allowed here")
    if re.search(r"\b(oauth_\w+|invites|password_hash|session_ver|pg_\w+|set_config|dblink|lo_\w+)\b", stripped, re.I):
        raise LedgerError("That table or function isn't available to queries")
    async with db.pool.connection() as conn:
        async with conn.transaction():
            await conn.execute("SET TRANSACTION READ ONLY")
            await conn.execute("SET LOCAL statement_timeout = '15s'")
            cur = await conn.execute(stripped)
            rows = await cur.fetchmany(max_rows + 1)
            cols = [d.name for d in cur.description] if cur.description else []
    truncated = len(rows) > max_rows
    return {"columns": cols, "rows": [jsonable(dict(r)) for r in rows[:max_rows]], "truncated": truncated}

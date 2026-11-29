"""FBA stock and inbound per seller SKU, for the whole catalog (Nick, Nov 29, 2026).

The daily job (jobs/fba_stock/fba_stock.py) reads Amazon's FBA inventory summaries through SP-API and posts the whole
account here, through the engine API (X-Engine-Key). Two tables (migrations in db.py):

- fba_stock: the latest read of every SKU. The post replaces it, and a SKU missing from a complete read is zeroed, so
  the table always matches the last full read.
- fba_stock_daily: one row per SKU per day, kept, so a day's figures can be compared later.

To review shows the per-ASIN roll-up: available (fulfillable), reserved, and inbound (working + shipped + receiving).
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

from . import db
from .orders import LedgerError, jsonable


def _int(v: Any, field: str) -> int:
    if v is None or v == "":
        return 0
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise LedgerError(f"{field} must be a whole number (got {v!r})")
    if n < 0:
        raise LedgerError(f"{field} can't be negative (got {n})")
    return n


def _sku(v: Any) -> str:
    s = str(v or "").strip()
    if not s or len(s) > 200:
        raise LedgerError("Each row needs a sku (1 to 200 characters)")
    return s


def _asin(v: Any) -> str:
    s = str(v or "").strip().upper()
    if len(s) != 10 or not s.isalnum():
        raise LedgerError(f"Bad ASIN {v!r}")
    return s


def clean_row(r: dict) -> dict:
    if not isinstance(r, dict):
        raise LedgerError("Each row must be an object")
    return {
        "sku": _sku(r.get("sku")),
        "asin": _asin(r.get("asin")),
        "fnsku": str(r.get("fnsku") or "").strip()[:40] or None,
        "fulfillable": _int(r.get("fulfillable"), "fulfillable"),
        "reserved": _int(r.get("reserved"), "reserved"),
        "inbound_working": _int(r.get("inbound_working"), "inbound_working"),
        "inbound_shipped": _int(r.get("inbound_shipped"), "inbound_shipped"),
        "inbound_receiving": _int(r.get("inbound_receiving"), "inbound_receiving"),
    }


async def store_snapshot(body: dict) -> dict:
    """POST body: {day: 'YYYY-MM-DD', read_at: ISO time, complete: true, rows: [...]}.

    Only a complete read may zero the SKUs it didn't list, so the job sends complete=true after its last page.
    """
    if not isinstance(body, dict):
        raise LedgerError("Body must be an object")
    rows_in = body.get("rows")
    if not isinstance(rows_in, list):
        raise LedgerError("rows must be a list")
    if len(rows_in) > 20000:
        raise LedgerError("At most 20,000 rows per post")
    if body.get("complete") is not True:
        raise LedgerError("Post complete=true only after the whole account has been read")
    try:
        day = date.fromisoformat(str(body.get("day") or ""))
        read_at = datetime.fromisoformat(str(body.get("read_at") or ""))
    except ValueError:
        raise LedgerError("day (YYYY-MM-DD) and read_at (ISO time) are required")
    if not rows_in:
        # A complete read with no SKUs would zero the whole table; refuse it rather than trust an empty page.
        raise LedgerError("A complete read has no rows; refusing to zero the whole table")
    rows = [clean_row(r) for r in rows_in]
    seen = {r["sku"] for r in rows}
    if len(seen) != len(rows):
        raise LedgerError("A SKU appears more than once in this post")

    async with db.pool.connection() as conn:
        async with conn.transaction():
            for r in rows:
                await conn.execute(
                    """INSERT INTO fba_stock (sku, asin, fnsku, fulfillable, reserved, inbound_working, inbound_shipped,
                           inbound_receiving, read_at)
                       VALUES (%(sku)s, %(asin)s, %(fnsku)s, %(fulfillable)s, %(reserved)s, %(inbound_working)s,
                               %(inbound_shipped)s, %(inbound_receiving)s, %(read_at)s)
                       ON CONFLICT (sku) DO UPDATE SET asin = EXCLUDED.asin, fnsku = EXCLUDED.fnsku,
                           fulfillable = EXCLUDED.fulfillable, reserved = EXCLUDED.reserved,
                           inbound_working = EXCLUDED.inbound_working, inbound_shipped = EXCLUDED.inbound_shipped,
                           inbound_receiving = EXCLUDED.inbound_receiving, read_at = EXCLUDED.read_at""",
                    {**r, "read_at": read_at},
                )
                await conn.execute(
                    """INSERT INTO fba_stock_daily (day, sku, asin, fulfillable, reserved, inbound)
                       VALUES (%s, %s, %s, %s, %s, %s)
                       ON CONFLICT (day, sku) DO UPDATE SET asin = EXCLUDED.asin, fulfillable = EXCLUDED.fulfillable,
                           reserved = EXCLUDED.reserved, inbound = EXCLUDED.inbound""",
                    (day, r["sku"], r["asin"], r["fulfillable"], r["reserved"],
                     r["inbound_working"] + r["inbound_shipped"] + r["inbound_receiving"]),
                )
            # SKUs this complete read didn't list have no stock and no inbound now: record zeros for today, then zero
            # them in fba_stock (the row is kept, so the daily history has no gap for them).
            gone = await conn.execute(
                "SELECT sku, asin FROM fba_stock WHERE read_at < %s AND NOT (sku = ANY(%s))",
                (read_at, list(seen)),
            )
            for g in await gone.fetchall():
                await conn.execute(
                    """INSERT INTO fba_stock_daily (day, sku, asin, fulfillable, reserved, inbound)
                       VALUES (%s, %s, %s, 0, 0, 0)
                       ON CONFLICT (day, sku) DO UPDATE SET fulfillable = 0, reserved = 0, inbound = 0""",
                    (day, g["sku"], g["asin"]),
                )
            cur = await conn.execute(
                """UPDATE fba_stock SET fulfillable = 0, reserved = 0, inbound_working = 0, inbound_shipped = 0,
                       inbound_receiving = 0, read_at = %s
                   WHERE read_at < %s AND NOT (sku = ANY(%s))""",
                (read_at, read_at, list(seen)),
            )
            zeroed = cur.rowcount
    return {"ok": True, "day": day.isoformat(), "rows": len(rows), "zeroed": zeroed}


def _rollup(stock_rows: list[dict]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for s in stock_rows:
        a = out.setdefault(s["asin"], {"available": 0, "reserved": 0, "inbound": 0, "read_at": None, "skus": []})
        inb = s["inbound_working"] + s["inbound_shipped"] + s["inbound_receiving"]
        a["available"] += s["fulfillable"]
        a["reserved"] += s["reserved"]
        a["inbound"] += inb
        if a["read_at"] is None or s["read_at"] > a["read_at"]:
            a["read_at"] = s["read_at"]
        a["skus"].append({"sku": s["sku"], "fulfillable": s["fulfillable"], "reserved": s["reserved"], "inbound": inb})
    return out


async def rollup(asins: list[str]) -> dict[str, dict]:
    """{ASIN: {available, reserved, inbound, read_at, skus}} for the ASINs given (missing ASINs are left out)."""
    asins = sorted({a for a in (str(x or "").strip().upper() for x in asins) if a})
    if not asins:
        return {}
    async with db.pool.connection() as conn:
        cur = await conn.execute(
            """SELECT sku, asin, fulfillable, reserved, inbound_working, inbound_shipped, inbound_receiving, read_at
               FROM fba_stock WHERE asin = ANY(%s) ORDER BY sku""",
            (asins,),
        )
        rows = [dict(r) for r in await cur.fetchall()]
    return jsonable(_rollup(rows))


async def for_asin(asin: str) -> dict:
    a = _asin(asin)
    data = await rollup([a])
    return {"asin": a, "stock": data.get(a)}


async def status() -> dict:
    """When the daily read last ran, and how many SKUs it covers. For the System map and checks."""
    async with db.pool.connection() as conn:
        cur = await conn.execute(
            """SELECT count(*) AS skus, count(DISTINCT asin) AS asins, max(read_at) AS read_at,
                      (SELECT max(day) FROM fba_stock_daily) AS last_day
               FROM fba_stock"""
        )
        row = dict(await cur.fetchone())
    return jsonable(row)

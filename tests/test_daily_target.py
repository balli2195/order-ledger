"""Daily spend target per month (Nick, Dec 8, 2026). Needs an empty throwaway Postgres.

Run: TEST_DATABASE_URL=postgresql://... python3 -m unittest tests/test_daily_target.py
"""
import os
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

URL = os.environ.get("TEST_DATABASE_URL", "")
if URL:
    os.environ["DATABASE_URL"] = URL

from app import db, orders as o  # noqa: E402


@unittest.skipUnless(URL, "TEST_DATABASE_URL not set")
class DailyTarget(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await db.open_pool()
        async with db.pool.connection() as c:
            await c.execute("DELETE FROM settings WHERE key='daily_targets'")
            await c.execute("DELETE FROM orders")
            for d in ("2026-10-05", "2026-11-05"):
                await c.execute("INSERT INTO orders (order_date, store, order_total) VALUES (%s, 'S', 100)", (d,))
        self.actor = o.Actor(user_id=None, label="t", source="web")

    async def asyncTearDown(self):
        await db.pool.close()

    async def months(self):
        return {m["month"]: m["target"] for m in await o.monthly_spend(24)}

    async def test_edit_changes_only_its_month(self):
        self.assertEqual(await self.months(), {"2026-10": 6800 * 31, "2026-11": 6800 * 30})
        await o.set_daily_target(self.actor, 7000, "2026-11")
        await o.set_daily_target(self.actor, 5000, "2026-10")
        await o.set_daily_target(self.actor, 7100, "2026-11")
        self.assertEqual(await self.months(), {"2026-10": 5000 * 31, "2026-11": 7100 * 30})
        s = await o.suggestions()
        self.assertEqual((s["daily_target"], s["daily_targets"]), (6800.0, {"2026-10": 5000.0, "2026-11": 7100.0}))

    async def test_default_month_and_bad_input(self):
        self.assertEqual(await o.set_daily_target(self.actor, 1), datetime.now(ZoneInfo("America/Chicago")).strftime("%Y-%m"))
        for amount, month in ((1, "2026-13"), (1, "x"), (float("nan"), "2026-12"), (-5, "2026-12")):
            with self.assertRaises(o.LedgerError):
                await o.set_daily_target(self.actor, amount, month)

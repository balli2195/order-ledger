"""Tests for duplicating a lead to today (app/leads.py duplicate_lead). Needs an empty throwaway Postgres.

Run: TEST_DATABASE_URL=postgresql://... python3 -m unittest tests/test_duplicate_lead.py
"""
import os
import unittest
from datetime import datetime
from unittest import mock
from zoneinfo import ZoneInfo

URL = os.environ.get("TEST_DATABASE_URL", "")
if URL:
    os.environ["DATABASE_URL"] = URL

from app import db, hazmat, leads as L, sellable  # noqa: E402
from app.orders import Actor, LedgerError  # noqa: E402


@unittest.skipUnless(URL, "TEST_DATABASE_URL not set")
class DuplicateLead(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for target, name in ((hazmat, "check"), (sellable, "ensure")):   # no Keepa or Amazon calls
            p = mock.patch.object(target, name, mock.AsyncMock(return_value={}))
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(L, "maybe_score")
        self.score = p.start()
        self.addCleanup(p.stop)
        await db.open_pool()
        async with db.pool.connection() as c:
            await c.execute("DELETE FROM leads")
            uid = (await (await c.execute("INSERT INTO users (email, name, role) VALUES ('t@example.test', 'Tasha', 'editor') "
                                          "ON CONFLICT (email) DO UPDATE SET name='Tasha' RETURNING id")).fetchone())["id"]
            set_id = (await (await c.execute("INSERT INTO lead_sets (name) VALUES ('s') RETURNING id")).fetchone())["id"]
            self.src = (await (await c.execute(
                "INSERT INTO leads (airtable_id, asin, lead_date, product_name, sourced_by, stores, brands, store_link, cost, promo_code, "
                "va_notes, feedback, buy_qty, qty_ordered, buyer_notes, lead_score_band, lead_score_roi, lead_score_notes, claude_buy_qty, "
                "claude_buy_note, replen, extra, set_id) VALUES ('rec1','B000000001','2026-11-01','Thing','Ariane','{Sephora}','{Dior}',"
                "'https://x.test/a',12.34,'SAVE','vn','Good lead',20,15,'sold out',9,0.4,'n',8,'c',true,'{\"a\":1}',%s) RETURNING *",
                (set_id,))).fetchone())
        self.uid = uid
        self.actor = Actor(uid, "Tasha", "web")

    async def asyncTearDown(self):
        await db.close_pool()

    async def rows(self):
        async with db.pool.connection() as c:
            return await (await c.execute("SELECT * FROM leads ORDER BY created_at")).fetchall()

    async def test_copy_and_original(self):
        new = await L.duplicate_lead(self.actor, str(self.src["id"]))
        old, copy = await self.rows()
        self.assertEqual(dict(old), dict(self.src))   # original untouched, updated_at included
        self.assertEqual(str(copy["id"]), new["id"])
        for k in L.DUP_FIELDS:
            self.assertEqual(copy[k], old[k], k)
        self.assertEqual(copy["lead_date"], datetime.now(ZoneInfo("America/Chicago")).date())
        self.assertEqual((copy["sourced_by"], copy["created_by"]), ("Tasha", self.uid))
        for k in ("airtable_id", "feedback", "buy_qty", "qty_ordered", "buyer_notes", "lead_score_band", "lead_score_roi", "lead_score_notes",
                  "lead_score_at", "claude_buy_qty", "claude_buy_note", "set_id", "expected_spend", "actual_spend", "left_to_buy"):
            self.assertIsNone(copy[k], k)
        self.assertEqual(copy["extra"], {})
        self.score.assert_called_once()
        async with db.pool.connection() as c:
            a = await (await c.execute("SELECT * FROM audit_log WHERE entity_id=%s", (copy["id"],))).fetchone()
        self.assertEqual((a["action"], a["user_id"], a["after"]["duplicated_from"]), ("create", self.uid, str(old["id"])))

    async def test_second_copy_today_needs_confirm(self):
        await L.duplicate_lead(self.actor, str(self.src["id"]))
        r = await L.duplicate_lead(self.actor, str(self.src["id"]))
        self.assertEqual((r["needs_confirm"], r["existing"], len(await self.rows())), (True, 1, 2))
        await L.duplicate_lead(self.actor, str(self.src["id"]), confirm=True)
        self.assertEqual(len(await self.rows()), 3)

    async def test_missing(self):
        with self.assertRaises(LedgerError):
            await L.duplicate_lead(self.actor, "00000000-0000-0000-0000-000000000000")


if __name__ == "__main__":
    unittest.main()

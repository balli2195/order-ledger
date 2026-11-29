"""Tests for the daily FBA stock read: the parser in jobs/fba_stock and the Hub's roll-up and checks in app/fba_stock.py.

Run: python3 -m unittest tests/test_fba_stock.py
"""
import importlib.util
import pathlib
import unittest
from datetime import datetime, timezone

ROOT = pathlib.Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("fba_stock_job", ROOT / "jobs" / "fba_stock" / "fba_stock.py")
job = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(job)

from app import fba_stock  # noqa: E402
from app.orders import LedgerError  # noqa: E402


def summary(sku, asin, **d):
    details = {
        "fulfillableQuantity": 0,
        "inboundWorkingQuantity": 0,
        "inboundShippedQuantity": 0,
        "inboundReceivingQuantity": 0,
        "reservedQuantity": {"pendingTransshipmentQuantity": 0, "fcProcessingQuantity": 0},
    }
    details.update(d)
    return {"sellerSku": sku, "asin": asin, "fnSku": "X" + sku, "inventoryDetails": details}


class ParseSummaries(unittest.TestCase):
    def test_maps_every_field_and_totals(self):
        pages = [{"payload": {"inventorySummaries": [
            summary("A-1", "B000000001", fulfillableQuantity=5, inboundWorkingQuantity=2, inboundShippedQuantity=3,
                    inboundReceivingQuantity=1,
                    reservedQuantity={"pendingTransshipmentQuantity": 4, "fcProcessingQuantity": 1}),
            summary("A-2", "B000000002", fulfillableQuantity=7),
        ]}}]
        rows, totals = job.parse_summaries(pages)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["fulfillable"], 5)
        self.assertEqual(rows[0]["reserved"], 5)
        self.assertEqual(rows[0]["inbound_working"], 2)
        self.assertEqual(rows[0]["inbound_shipped"], 3)
        self.assertEqual(rows[0]["inbound_receiving"], 1)
        self.assertEqual(totals, {"skus": 2, "asins": 2, "fulfillable": 12, "reserved": 5, "inbound": 6})

    def test_same_sku_on_two_pages_counts_once(self):
        pages = [
            {"payload": {"inventorySummaries": [summary("A-1", "B000000001", fulfillableQuantity=5)]}},
            {"payload": {"inventorySummaries": [summary("A-1", "B000000001", fulfillableQuantity=5)]}},
        ]
        rows, totals = job.parse_summaries(pages)
        self.assertEqual(len(rows), 1)
        self.assertEqual(totals["fulfillable"], 5)

    def test_rows_without_sku_or_asin_are_skipped(self):
        pages = [{"payload": {"inventorySummaries": [{"sellerSku": "A-1"}, {"asin": "B000000001"}]}}]
        rows, _ = job.parse_summaries(pages)
        self.assertEqual(rows, [])


class Rollup(unittest.TestCase):
    def test_sums_skus_per_asin_and_keeps_the_latest_read(self):
        t1 = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
        t2 = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)
        stock = [
            {"sku": "A", "asin": "B000000001", "fulfillable": 4, "reserved": 1, "inbound_working": 0,
             "inbound_shipped": 2, "inbound_receiving": 0, "read_at": t1},
            {"sku": "B", "asin": "B000000001", "fulfillable": 6, "reserved": 0, "inbound_working": 1,
             "inbound_shipped": 0, "inbound_receiving": 3, "read_at": t2},
        ]
        out = fba_stock._rollup(stock)
        a = out["B000000001"]
        self.assertEqual(a["available"], 10)
        self.assertEqual(a["reserved"], 1)
        self.assertEqual(a["inbound"], 6)
        self.assertEqual(a["read_at"], t2)
        self.assertEqual([s["sku"] for s in a["skus"]], ["A", "B"])

    def test_an_asin_with_zero_stock_still_reports_zeros(self):
        t = datetime(2026, 11, 29, tzinfo=timezone.utc)
        out = fba_stock._rollup([{"sku": "Z", "asin": "B000000009", "fulfillable": 0, "reserved": 0,
                                  "inbound_working": 0, "inbound_shipped": 0, "inbound_receiving": 0, "read_at": t}])
        self.assertEqual(out["B000000009"]["available"], 0)
        self.assertEqual(out["B000000009"]["inbound"], 0)


class Validation(unittest.TestCase):
    def good(self, **kw):
        r = {"sku": "A-1", "asin": "b000000001", "fulfillable": "3"}
        r.update(kw)
        return r

    def test_cleans_types_and_upcases_asin(self):
        out = fba_stock.clean_row(self.good())
        self.assertEqual(out["asin"], "B000000001")
        self.assertEqual(out["fulfillable"], 3)
        self.assertEqual(out["inbound_shipped"], 0)

    def test_rejects_negative_and_bad_asin(self):
        with self.assertRaises(LedgerError):
            fba_stock.clean_row(self.good(fulfillable=-1))
        with self.assertRaises(LedgerError):
            fba_stock.clean_row(self.good(asin="nope"))


if __name__ == "__main__":
    unittest.main()

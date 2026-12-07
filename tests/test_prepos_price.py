"""Sell price sent to PrepOS (app/prepos.py add_prices). No network.

Run: python3 -m unittest tests/test_prepos_price.py
"""
import unittest
from unittest import mock

from app import prepos as P


class SellPrice(unittest.IsolatedAsyncioTestCase):
    async def sell(self, products, offers):
        calls = []

        class Client:
            def __init__(self, **kw): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): pass
            async def get(self, url, params):
                calls.append(params)
                return mock.Mock(json=lambda: {"products": offers if "offers" in params else products})

        line = {"asin": "B0", "title": "t"}
        with mock.patch.object(P, "KEEPA_KEY", "k"), mock.patch.object(P.httpx, "AsyncClient", Client):
            await P.add_prices([line])
        return line, calls

    OLD_BB = {"asin": "B0", "stats": {"buyBoxPrice": -1}, "csv": [None] * 18 + [[1, 6000, 0, 2, -1, -1]]}

    @staticmethod
    def offers(*rows, ok=True, live=None):
        o = [{"isFBA": f, "condition": c, "offerCSV": [1, 1, 0, 2, p, s]} for f, c, p, s in rows]
        return [{"asin": "B0", "offersSuccessful": ok, "offers": o, "liveOffersOrder": list(range(len(o))) if live is None else live}]

    async def test_buy_box_now(self):
        line, calls = await self.sell([{"asin": "B0", "stats": {"buyBoxPrice": 5000, "buyBoxShipping": 0}}], [])
        self.assertEqual((line["sell"], line["bb"], len(calls)), (55.0, 50.0, 1))

    async def test_old_buy_box_ignored_for_lowest_fba(self):
        line, _ = await self.sell([self.OLD_BB], self.offers((False, 1, 7999, 699), (True, 1, 9132, 0), (True, 1, 9900, 0), (True, 2, 3000, 0)))
        self.assertEqual((line["sell"], line["bb"]), (100.45, None))

    async def test_dead_offer_ignored(self):
        line, _ = await self.sell([self.OLD_BB], self.offers((True, 1, 5000, 0), (True, 1, 9132, 0), live=[1]))
        self.assertEqual(line["sell"], 100.45)

    async def test_blank_when_no_fba_or_offers_failed(self):
        for o in (self.offers((False, 1, 7999, 0)), self.offers((True, 1, 9132, 0), ok=False), []):
            line, _ = await self.sell([self.OLD_BB], o)
            self.assertIsNone(line["sell"])

    async def test_listing_price_rule_unchanged(self):
        class C:
            def __init__(self, **kw): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): pass
            async def get(s, url, params): return mock.Mock(json=lambda: {"products": [self.OLD_BB]})
        with mock.patch.object(P, "KEEPA_KEY", "k"), mock.patch.object(P.httpx, "AsyncClient", C):
            self.assertEqual((await P.keepa_prices(["B0"]))["B0"]["bb"], 60.0)


if __name__ == "__main__":
    unittest.main()

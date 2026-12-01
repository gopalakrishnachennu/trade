import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from polymarket_bot.maker_lab import MakerBook
from polymarket_bot.models import PricePoint

END = 1_800_000_300


def mkt(slug="m1"):
    return SimpleNamespace(slug=slug, window_end=datetime.fromtimestamp(END, timezone.utc))


def sig(slug="m1", side="up", p=0.60, secs=200):
    return {"market_slug": slug, "side": side, "asset": "btc", "horizon": "5m", "model_prob": p,
            "seconds_remaining": secs, "price_to_beat": 100.0}


def settle(points, end):
    for pt in points:
        if pt.ts == end - 1:
            return pt.close
    return None


class TestMaker(unittest.TestCase):
    def setUp(self):
        self.mb = MakerBook(Path(tempfile.mkdtemp()), 1000.0)
        self.markets = {"m1": mkt()}

    def book(self, ts, up_bid, up_ask):
        return {"m1": {"polled_ts": ts, "up_bid": up_bid, "up_ask": up_ask,
                       "down_bid": round(1 - up_ask, 2), "down_ask": round(1 - up_bid, 2)}}

    def test_quote_below_fair_and_no_fee(self):
        self.mb.step(1000.0, self.markets, self.book(999, 0.50, 0.52), [sig(p=0.60)], {}, settle)
        q = self.mb.quotes[("m1", "up")]
        self.assertAlmostEqual(q["px"], 0.51)           # min(0.57, bid+1c, ask-1c)
        self.assertGreaterEqual(q["p"] - q["px"], 0.04)

    def test_no_quote_without_margin(self):
        self.mb.step(1000.0, self.markets, self.book(999, 0.58, 0.60), [sig(p=0.60)], {}, settle)
        self.assertEqual(self.mb.quotes, {})

    def test_no_fill_before_rest_time(self):
        self.mb.step(1000.0, self.markets, self.book(999, 0.50, 0.52), [sig(p=0.60)], {}, settle)
        self.mb.step(1001.0, self.markets, self.book(1001, 0.50, 0.51), [sig(p=0.60)], {}, settle)
        self.assertEqual(self.mb.open_orders(), [])

    def test_fill_needs_later_book_and_rest_time(self):
        self.mb.step(1000.0, self.markets, self.book(999, 0.50, 0.52), [sig(p=0.60)], {}, settle)
        self.mb.step(1001.0, self.markets, self.book(1001, 0.50, 0.52), [sig(p=0.60)], {}, settle)
        self.assertEqual(self.mb.open_orders(), [])      # nobody sold at our price yet
        self.mb.step(1003.0, self.markets, self.book(1003, 0.50, 0.51), [sig(p=0.60)], {}, settle)
        self.assertEqual(len(self.mb.open_orders()), 1)
        o = self.mb.open_orders()[0]
        self.assertEqual(o["fee_usd"], 0.0)
        self.assertLessEqual(o["cost_usd"], 12.0)

    def test_settle_win_and_persist(self):
        self.mb.step(1000.0, self.markets, self.book(999, 0.50, 0.52), [sig(p=0.60)], {}, settle)
        self.mb.step(1003.0, self.markets, self.book(1003, 0.50, 0.51), [sig(p=0.60)], {}, settle)
        pts = {"btc": [PricePoint(ts=END - 1, close=101.0, tick_count=60)]}
        self.mb.step(END + 10, self.markets, {}, [], pts, settle)
        o = list(self.mb.orders.values())[0]
        self.assertEqual(o["result"], "win")
        self.assertGreater(o["pnl_usd"], 0)
        again = MakerBook(self.mb.dir.parent, 1000.0)
        self.assertEqual(list(again.orders.values())[0]["status"], "settled")
        self.assertAlmostEqual(again.cash, self.mb.cash)
        m = again.metrics_entry("America/New_York")
        self.assertEqual(m["metrics"]["trades"], 1)


if __name__ == "__main__":
    unittest.main()

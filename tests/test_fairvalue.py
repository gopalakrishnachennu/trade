"""Tests for the fair-value models (fair_v2 index-only, fair_v3 spot-aware) and the
verified settlement rule. Paper only."""

from __future__ import annotations

import math
import random
import unittest

from polymarket_bot import fairvalue as fv
from polymarket_bot.executor import settlement_value
from polymarket_bot.models import PricePoint


def smoothed_series(t0: int, n: int, sigma: float = 1e-4, seed: int = 1, start: float = 60000.0):
    """Real price = GBM with per-second vol sigma; published index = 60 s rolling mean."""
    rnd = random.Random(seed)
    p = [start]
    for _ in range(n + 60):
        p.append(p[-1] * math.exp(sigma * rnd.gauss(0, 1)))
    spot = p[60:]
    idx = [sum(p[i:i + 60]) / 60 for i in range(n)]
    return ([PricePoint(ts=t0 + i, close=idx[i], tick_count=60) for i in range(n)],
            [PricePoint(ts=t0 + i, close=spot[i], tick_count=1) for i in range(n)])


class TestSettlement(unittest.TestCase):
    def test_value_at_t_minus_1(self):
        pts = [PricePoint(ts=100 + i, close=float(i), tick_count=60) for i in range(50)]
        self.assertEqual(settlement_value(pts, 140), 39.0)
        self.assertIsNone(settlement_value(pts, 200))   # print not there yet


class TestVeff(unittest.TestCase):
    def test_shape(self):
        self.assertAlmostEqual(fv.veff(600), 600 - 40 + 1)
        self.assertAlmostEqual(fv.veff(30), 30 ** 3 / (3 * 3600) + 1)
        self.assertLess(fv.veff(10), fv.veff(59))
        self.assertGreater(fv.veff(61), fv.veff(59))


class TestIndexModel(unittest.TestCase):
    def setUp(self):
        self.idx, self.spot = smoothed_series(1_000_000, 4000, sigma=1e-4)

    def test_sigma_recovers_true_vol(self):
        # 1 s changes of the smoothed index would give ~1/8 of the true vol; the model
        # must recover the true per-second vol from 300 s changes.
        s = fv.sigma_per_second(self.idx)
        self.assertGreater(s, 0.6e-4)
        self.assertLess(s, 1.6e-4)

    def test_probability_monotone_and_bounded(self):
        m = fv.FairValueModel()
        now = self.idx[-1].ts + 1
        a = self.idx[-1].close
        p_hi = m.prob_up(self.idx, a * 0.995, now + 600, now, "15m")
        p_mid = m.prob_up(self.idx, a, now + 600, now, "15m")
        p_lo = m.prob_up(self.idx, a * 1.005, now + 600, now, "15m")
        self.assertTrue(0 < p_lo < p_mid < p_hi < 1)

    def test_expired_window_is_certain(self):
        m = fv.FairValueModel()
        now = self.idx[-1].ts + 1
        a = self.idx[-1].close
        self.assertEqual(m.prob_up(self.idx, a * 0.99, now, now, "5m"), 1.0)


class TestSpotModel(unittest.TestCase):
    def test_spot_used_and_fallback(self):
        idx, spot = smoothed_series(2_000_000, 4000, sigma=1e-4, seed=7)
        m = fv.SpotFairValueModel()
        now = idx[-1].ts + 1
        K = idx[-1].close
        p, src = m.prob_up_spot(idx, spot, K, now + 300, now, "5m")
        self.assertEqual(src, "spot")
        self.assertTrue(0 < p < 1)
        p2, src2 = m.prob_up_spot(idx, None, K, now + 300, now, "5m")
        self.assertEqual(src2, "index")
        self.assertTrue(0 < p2 < 1)

    def test_spot_leads_index(self):
        # spot well above its own 60 s average -> the index is heading up
        idx, spot = smoothed_series(3_000_000, 4000, sigma=1e-4, seed=3)
        bump = [PricePoint(ts=p.ts, close=p.close * (1.002 if p.ts > spot[-1].ts - 20 else 1.0),
                           tick_count=1) for p in spot]
        m = fv.SpotFairValueModel()
        now = idx[-1].ts + 1
        K = idx[-1].close
        p_flat, _ = m.prob_up_spot(idx, spot, K, now + 120, now, "5m")
        p_up, _ = m.prob_up_spot(idx, bump, K, now + 120, now, "5m")
        self.assertGreater(p_up, p_flat)


class TestIncrementalFeed(unittest.TestCase):
    def test_merge_and_trim(self):
        from polymarket_bot.feeds import PriceFeed

        class FakeClient:
            def __init__(self):
                self.calls = []

            def asset_price_history(self, keys, start, end, bucket):
                self.calls.append((start, end))
                cand = [{"timestamp": t, "close": 100.0 + t % 7, "tickCount": 60} for t in range(start, end + 1)]
                return {"series": [{"asset": {"symbol": "btc"}, "candles": cand}]}

        class Cfg:
            price_lookback_seconds = 3600
            price_bucket = "ASSET_PRICE_BUCKET_1S"

        c = FakeClient()
        f = PriceFeed(c, Cfg())
        f.poll(["btc"])
        f.poll(["btc"])
        self.assertEqual(len(c.calls), 2)
        self.assertLessEqual(c.calls[1][1] - c.calls[1][0], 200)      # incremental second call
        pts = f.points("btc")
        self.assertGreaterEqual(len(pts), 3500)
        self.assertEqual(len({p.ts for p in pts}), len(pts))


class TestBlendAndRules(unittest.TestCase):
    def test_blend_prob(self):
        c = [0.0, 0.76, 0.41]
        self.assertIsNone(fv.blend_prob(0.7, 0.50, 0.45, c))          # crossed book
        self.assertIsNone(fv.blend_prob(0.7, None, 0.45, c))
        p_agree = fv.blend_prob(0.9, 0.80, 0.22, c)                    # both favour Up
        self.assertGreater(p_agree, 0.79)
        p_dis = fv.blend_prob(0.2, 0.80, 0.22, c)                      # model disagrees
        self.assertLess(p_dis, p_agree)
        self.assertAlmostEqual(fv.blend_prob(0.5, 0.51, 0.51, c), 0.5, places=6)   # symmetric

    def test_consistent_book_rule(self):
        from types import SimpleNamespace
        from polymarket_bot.rules import ConsistentBook
        r = ConsistentBook()
        cfg = SimpleNamespace(require_consistent_book=True)
        self.assertIsNotNone(r.check(SimpleNamespace(cfg=cfg, spread=-0.05)))
        self.assertIsNone(r.check(SimpleNamespace(cfg=cfg, spread=0.02)))
        self.assertIsNone(r.check(SimpleNamespace(cfg=SimpleNamespace(require_consistent_book=False), spread=-0.05)))


class TestStrategyThresholdAndFillLog(unittest.TestCase):
    def test_baseline_uses_per_horizon_threshold(self):
        from polymarket_bot import strategies as strat
        sig = {"model_prob": 0.9, "ask": 0.5, "edge_after_fees": 0.3, "horizon": "5m",
               "rule_checks": [{"name": "min_edge_after_fees", "passed": False, "threshold": 0.99, "value": 0.3}]}
        ok, _ = strat.evaluate("baseline", None, sig, 0.06)
        self.assertFalse(ok)                      # 5m disabled by its 0.99 threshold
        sig["rule_checks"][0]["threshold"] = 0.06
        ok, _ = strat.evaluate("baseline", None, sig, 0.06)
        self.assertTrue(ok)

    def test_fill_quality_log(self):
        import csv, tempfile
        from pathlib import Path
        from polymarket_bot.runtime.workers import _log_fill_quality
        d = Path(tempfile.mkdtemp())
        _log_fill_quality(d, {"cid": "x", "action": "filled", "quote_age": 1.2})
        _log_fill_quality(d, {"cid": "y", "action": "skipped", "reason": "stale"})
        rows = list(csv.DictReader((d / "fill_quality.csv").open()))
        self.assertEqual([r["cid"] for r in rows], ["x", "y"])


class TestLossControls(unittest.TestCase):
    def cfg(self, extra_rules=None, extra_sizing=None):
        from polymarket_bot.config import load_config
        c = load_config("config.yaml")
        c.raw.setdefault("rules", {}).update(extra_rules or {})
        c.raw.setdefault("sizing", {}).update(extra_sizing or {})
        return c

    def test_price_scaled_edge(self):
        c = self.cfg({"min_edge_by_horizon": {"5m": 0.06}, "edge_price_slope": 0.15, "edge_price_pivot": 0.6})
        self.assertAlmostEqual(c.min_edge_for("5m", 0.5), 0.06)
        self.assertAlmostEqual(c.min_edge_for("5m", 0.8), 0.09)
        self.assertAlmostEqual(c.min_edge_for("5m"), 0.06)

    def test_loss_cap_limits_contracts(self):
        from types import SimpleNamespace
        from polymarket_bot.sizing import size_order
        c = self.cfg(extra_sizing={"max_loss_per_trade_usd": 12, "max_contracts": 25})
        sig = SimpleNamespace(model_prob=0.95, ask=0.80, fee_per_contract=0.095 * 0.8 * 0.2,
                              liquidity_contracts=1000)
        mkt = SimpleNamespace(min_trade_qty=1)
        n, cost, fee = size_order(sig, mkt, 5000.0, c)
        self.assertGreater(n, 0)
        self.assertLessEqual(cost, 12.0 + 1e-9)


if __name__ == "__main__":
    unittest.main()

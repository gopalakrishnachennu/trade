"""Tests for the 2026-11-28 edge-research changes (paper only).

blend_w parameter, favorite_band strategy, shadow-only guard, flat-stake sizing,
correlation caps, fee carried in signal dicts, and the outcome recorder.
"""

from __future__ import annotations

import csv
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from polymarket_bot import strategies as strat
from polymarket_bot import reviewer
from polymarket_bot.models import PricePoint


def mk_market(slug="m1", asset="btc", end=None, strike=100.0):
    from polymarket_bot.models import Market
    end = end or (datetime.now(timezone.utc) + timedelta(minutes=5))
    return Market(id=slug, slug=slug, question="", asset=asset, horizon="5m", index_symbol=asset,
                  window_start=end - timedelta(minutes=5), window_end=end, price_to_beat=strike,
                  price_decimals=2, fee_coefficient=None, min_trade_qty=1.0, tick_size=0.01, status="open", active=True, closed=False)


def mk_order(i, side, asset):
    from polymarket_bot.models import PaperOrder
    return PaperOrder(id=str(i), ts="", market_slug=f"s{i}", asset=asset, horizon="5m", side=side,
                      contracts=1, price=0.5, fee_usd=0, cost_usd=1, model_prob=0.5, edge_after_fees=0.0,
                      price_to_beat=1.0, window_end="2026-11-25T12:00:00+00:00")


def base_checks(**fail):
    names = ["price_to_beat_known", "window_timing", "max_spread", "min_liquidity",
             "ask_bounds", "min_edge_after_fees"]
    return [{"name": n, "passed": not fail.get(n, False), "detail": "x" if fail.get(n) else None} for n in names]


def sig(ask=0.5, spread=0.02, model=0.6, edge=None, **fail):
    fee = 0.095 * ask * (1 - ask)
    return {"ask": ask, "spread": spread, "model_prob": model,
            "edge_after_fees": (model - ask - fee) if edge is None else edge,
            "horizon": "5m", "seconds_remaining": 120, "rule_checks": base_checks(**fail)}


class TestBlend(unittest.TestCase):
    def test_model_only_strategies_unchanged(self):
        s = sig(ask=0.5, model=0.6)
        p, e = strat.decision_prob("baseline", None, s)
        self.assertEqual(p, 0.6)
        self.assertEqual(e, s["edge_after_fees"])

    def test_blend_probability_and_edge(self):
        s = sig(ask=0.50, spread=0.02, model=0.70)   # mid = 0.49
        p, e = strat.decision_prob("baseline", {"blend_w": 0.5}, s)
        self.assertAlmostEqual(p, 0.5 * 0.70 + 0.5 * 0.49)
        self.assertAlmostEqual(e, p - 0.50 - 0.095 * 0.25)

    def test_blend_gate(self):
        B = {"blend_w": 0.5, "min_edge": 0.02}
        ok, _ = strat.evaluate("baseline", B, sig(ask=0.50, model=0.70), 0.04)  # blend edge ≈ 0.071
        self.assertTrue(ok)
        ok, _ = strat.evaluate("baseline", B, sig(ask=0.50, model=0.56), 0.04)  # blend edge < 0.02
        self.assertFalse(ok)

    def test_blend_respects_hard_min_edge(self):
        ok, checks = strat.evaluate("baseline", {"blend_w": 0.5, "min_edge": 0.0}, sig(ask=0.50, model=0.545), 0.0)
        self.assertFalse(ok)
        thr = [c for c in checks if c["name"] == "min_edge_after_fees"][0]["threshold"]
        self.assertEqual(thr, strat.HARD_MIN_EDGE)

    def test_blend_still_needs_data_quality(self):
        ok, _ = strat.evaluate("baseline", {"blend_w": 0.5}, sig(ask=0.50, model=0.70, max_spread=True), 0.04)
        self.assertFalse(ok)


class TestFavoriteBand(unittest.TestCase):
    def test_passes_in_band_even_if_base_ask_and_edge_fail(self):
        s = sig(ask=0.94, spread=0.01, model=0.95, ask_bounds=True, min_edge_after_fees=True)
        ok, checks = strat.evaluate("favorite_band", None, s, 0.04)
        self.assertTrue(ok, checks)

    def test_band_and_spread_filters(self):
        self.assertFalse(strat.evaluate("favorite_band", None, sig(ask=0.88, spread=0.01, ask_bounds=False), 0.04)[0])
        self.assertFalse(strat.evaluate("favorite_band", None, sig(ask=0.98, spread=0.01, ask_bounds=True), 0.04)[0])
        self.assertFalse(strat.evaluate("favorite_band", None, sig(ask=0.94, spread=0.04, ask_bounds=True), 0.04)[0])

    def test_other_data_quality_checks_never_relaxed(self):
        for name in ("price_to_beat_known", "window_timing", "max_spread", "min_liquidity"):
            s = sig(ask=0.94, spread=0.01, ask_bounds=True, **{name: True})
            self.assertFalse(strat.evaluate("favorite_band", None, s, 0.04)[0], name)

    def test_relaxation_only_for_shadow_only_names(self):
        s = sig(ask=0.94, spread=0.01, model=0.99, ask_bounds=True)
        self.assertFalse(strat.evaluate("favorite", None, s, 0.04)[0])

    def test_shadow_only_cannot_become_active(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(ValueError):
                strat.write_active(Path(d), "favorite_band", None, reason="t", actor="t")
            p = strat.strategies_dir(Path(d)) / "active.json"
            p.write_text('{"active": "favorite_band", "params": {}}')
            self.assertEqual(strat.read_active(Path(d))["active"], "baseline")

    def test_gate_refuses_shadow_only(self):
        m = {"favorite_band": {"metrics": {"trades": 999, "pnl": 999}}, "baseline": {"metrics": {}}}
        g = reviewer.gate(m, "baseline", "favorite_band", reviewer.read_settings(Path(tempfile.mkdtemp())),
                          1000.0, None, walkforward=None)
        self.assertFalse(g["passed"])
        self.assertIn("shadow-only", g["checks"][-1]["detail"])

    def test_param_clamps(self):
        p = strat.clamp_params({"stake_usd": 500, "max_spread": 0.5, "blend_w": 3})
        self.assertEqual(p["stake_usd"], 50.0)
        self.assertEqual(p["max_spread"], 0.06)
        self.assertEqual(p["blend_w"], 1.0)


def _cfg(tmp: Path, **risk):
    from polymarket_bot.config import Config
    raw = {"mode": "paper", "paths": {"data_dir": str(tmp)},
           "risk": {"max_per_bet_usd": 50, "max_concurrent_positions": 8, "max_open_exposure_usd": 500, **risk},
           "sizing": {"kelly_fraction": 0.25, "max_fraction_of_bankroll": 0.05, "max_contracts": 25},
           "fees": {"theta": 0.095}}
    return Config(raw=raw, root=tmp)


class TestSizingAndRisk(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def _market(self, slug="m1", asset="btc"):
        return mk_market(slug, asset)

    def _signal(self, ask=0.94, prob=0.94, side="up"):
        from polymarket_bot.models import Signal
        return Signal(market_slug="m1", asset="btc", horizon="5m", side=side, model_prob=prob, ask=ask,
                      fee_per_contract=0.095 * ask * (1 - ask), edge_after_fees=0.0, spread=0.01,
                      liquidity_contracts=1000, spot=100, price_to_beat=100, seconds_remaining=120,
                      annualized_vol=0.5, reasons=[], passed=True)

    def test_flat_stake_sizes_when_kelly_is_zero(self):
        from polymarket_bot.sizing import size_order
        cfg = _cfg(self.tmp)
        c0, _, _ = size_order(self._signal(), self._market(), 1000.0, cfg)
        self.assertEqual(c0, 0.0)  # no model edge -> Kelly 0
        c, cost, _ = size_order(self._signal(), self._market(), 1000.0, cfg, stake_usd=25.0)
        self.assertGreater(c, 0)
        self.assertLessEqual(cost, 25.0 + 1e-9)

    def test_flat_stake_still_capped(self):
        from polymarket_bot.sizing import size_order
        cfg = _cfg(self.tmp)
        _, cost, _ = size_order(self._signal(ask=0.5), self._market(), 200.0, cfg, stake_usd=50.0)
        self.assertLessEqual(cost, 200.0 * 0.05 + 1e-9)   # max_fraction_of_bankroll
        c, _, _ = size_order(self._signal(ask=0.1), self._market(), 10000.0, cfg, stake_usd=50.0)
        self.assertLessEqual(c, 25)                       # max_contracts

    def test_caps_off_by_default(self):
        from polymarket_bot.risk import RiskManager
        cfg = _cfg(self.tmp)
        self.assertEqual(cfg.max_same_side_positions, 0)
        self.assertEqual(cfg.max_positions_per_asset, 0)


class TestCodecFee(unittest.TestCase):
    def test_signal_dict_carries_fee(self):
        from polymarket_bot.runtime.codec import signal_to_dict
        s = TestSizingAndRisk()._signal(ask=0.5)
        self.assertAlmostEqual(signal_to_dict(s)["fee_per_contract"], 0.095 * 0.25)


class TestOutcomeRecorder(unittest.TestCase):
    def test_records_every_market_once(self):
        from polymarket_bot.outcomes import OutcomeRecorder
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "outcomes.csv"
            end = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)
            end_ts = int(end.timestamp())
            m_up = mk_market("a-up", "btc", end, 100.0)
            m_dn = mk_market("b-dn", "eth", end, 50.0)
            prices = {"btc": [PricePoint(ts=t, close=101.0, tick_count=1) for t in range(end_ts - 60, end_ts)],
                      "eth": [PricePoint(ts=t, close=49.0, tick_count=1) for t in range(end_ts - 60, end_ts)]}
            r = OutcomeRecorder(path)
            r.observe([m_up, m_dn])
            self.assertEqual(r.record_due(prices, now=end_ts - 5), [])     # not ended yet
            rows = r.record_due(prices, now=end_ts + 2)
            self.assertEqual({x["market_slug"]: x["result"] for x in rows}, {"a-up": "up", "b-dn": "down"})
            r.observe([m_up])
            self.assertEqual(r.record_due(prices, now=end_ts + 3), [])     # no duplicates
            r2 = OutcomeRecorder(path)                                     # survives restart
            r2.observe([m_up, m_dn])
            self.assertEqual(r2.record_due(prices, now=end_ts + 4), [])
            with path.open() as fh:
                got = list(csv.DictReader(fh))
            self.assertEqual(len(got), 2)
            self.assertEqual(list(got[0])[0], "ts")                        # archiver dates by ts

    def test_waits_for_prints_and_strike(self):
        from polymarket_bot.outcomes import OutcomeRecorder
        with tempfile.TemporaryDirectory() as d:
            end = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)
            m = mk_market("c", "btc", end, None)
            r = OutcomeRecorder(Path(d) / "o.csv")
            r.observe([m])
            self.assertEqual(r.record_due({"btc": []}, now=int(end.timestamp()) + 5), [])
            self.assertIn("c", r.pending)
            r.record_due({"btc": []}, now=int(end.timestamp()) + 10_000)  # gives up eventually
            self.assertNotIn("c", r.pending)


if __name__ == "__main__":
    unittest.main()


class TestHistorySettlement(unittest.TestCase):
    def test_stale_order_settles_from_history(self):
        from polymarket_bot.executor import PaperExecutor
        from polymarket_bot.risk import RiskManager, RiskState
        from polymarket_bot.store import Store
        tmp = Path(tempfile.mkdtemp())
        cfg = _cfg(tmp)
        store = Store(tmp / "t.sqlite", tmp / "t.csv", tmp / "e.csv", tmp / "q.csv")
        risk, st = RiskManager(cfg), RiskState(day=None, starting_day_equity=1000.0)
        ex = PaperExecutor(cfg, store, risk, st)
        end = datetime.now(timezone.utc) - timedelta(days=3)
        end_ts = int(end.timestamp())
        o = mk_order(1, "up", "btc")
        o.window_end = end.isoformat(); o.price_to_beat = 100.0; o.status = "open"; o.contracts = 10; o.cost_usd = 5
        risk.register_open(st, o)
        self.assertEqual(ex.settle_due({}, {"btc": []}), [])          # no fetcher: stays open
        calls = []
        def fetch(asset, start, stop):
            calls.append((asset, start, stop))
            return [PricePoint(ts=t, close=101.0, tick_count=1) for t in range(end_ts - 60, end_ts)]
        ex.history_fetcher = fetch
        done = ex.settle_due({}, {"btc": []})
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0].result, "win")
        self.assertEqual(calls[0][0], "btc")
        self.assertEqual(st.open_count, 0)

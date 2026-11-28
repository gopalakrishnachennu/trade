"""lock_mode: cooldown (default) stays unchanged; reduce keeps trading; off is loss-limit only."""

from __future__ import annotations

import unittest

from polymarket_bot import profit_lock as pl


def P(**kw):
    return pl.LockParams(**{"mode": "profit_lock", "target_pct": 0.05, "loss_limit_pct": 0.10,
                            "lock_ratio": 0.70, "locked_size_mult": 0.5, "adaptive": False,
                            "max_breaches": 3, "cooldown_minutes": (60, 120, 240), **kw})


class TestReduceLockMode(unittest.TestCase):
    def test_breach_does_not_pause_and_uses_ladder(self):
        # Hit target at +60, floor = 42. Fade to 40 → breach 1, still trading at 0.5×.
        settles = [(100.0, 60.0), (200.0, -20.0)]
        st = pl.evaluate(P(lock_mode="reduce"), 1000, settles, now=200.0)
        self.assertEqual(st.phase, "REDUCED")
        self.assertIsNone(st.reason)  # must not block entries
        self.assertAlmostEqual(st.size_mult, 0.5)
        self.assertEqual(st.breach_count, 1)
        self.assertAlmostEqual(st.segment_base_usd, 40.0)
        self.assertAlmostEqual(st.peak_usd, 40.0)
        self.assertAlmostEqual(st.floor_usd, 40.0)
        self.assertAlmostEqual(st.recover_peak, 60.0)

    def test_second_breach_goes_to_quarter_size(self):
        # After first re-arm at 40, a further fade is another breach (floor = 40).
        settles = [(100.0, 60.0), (200.0, -20.0), (300.0, -5.0)]
        st = pl.evaluate(P(lock_mode="reduce"), 1000, settles, now=300.0)
        self.assertEqual(st.phase, "REDUCED")
        self.assertIsNone(st.reason)
        self.assertAlmostEqual(st.size_mult, 0.25)
        self.assertEqual(st.breach_count, 2)
        self.assertGreaterEqual(st.reduce_step, 2)

    def test_third_breach_does_not_session_stop(self):
        settles = [(100.0, 60.0), (200.0, -20.0), (300.0, -5.0), (400.0, -5.0)]
        st = pl.evaluate(P(lock_mode="reduce"), 1000, settles, now=400.0)
        self.assertNotEqual(st.phase, "STOPPED_SESSION")
        self.assertEqual(st.phase, "REDUCED")
        self.assertIsNone(st.reason)
        self.assertAlmostEqual(st.size_mult, 0.25)  # floor of the ladder

    def test_restores_full_size_on_new_peak(self):
        # Breach to 40 (recover_peak 60). Climb through 61 → 1.0×, still not blocked.
        settles = [(100.0, 60.0), (200.0, -20.0), (300.0, 10.0), (400.0, 12.0)]
        st = pl.evaluate(P(lock_mode="reduce"), 1000, settles, now=400.0)
        self.assertEqual(st.phase, "LOCKED")
        self.assertTrue(st.recovered)
        self.assertAlmostEqual(st.size_mult, 1.0)
        self.assertIsNone(st.reason)
        self.assertAlmostEqual(st.pnl, 62.0)

    def test_session_loss_limit_still_stops(self):
        settles = [(100.0, -120.0)]
        st = pl.evaluate(P(lock_mode="reduce"), 1000, settles, now=100.0)
        self.assertEqual(st.phase, "STOPPED_LOSS")
        self.assertIsNotNone(st.reason)


class TestOffLockMode(unittest.TestCase):
    def test_no_floor_or_cooldown_but_loss_limit_holds(self):
        settles = [(100.0, 60.0), (200.0, -20.0), (300.0, -10.0)]
        st = pl.evaluate(P(lock_mode="off"), 1000, settles, now=300.0)
        self.assertEqual(st.phase, "TRADING")
        self.assertAlmostEqual(st.size_mult, 1.0)
        self.assertIsNone(st.reason)
        self.assertEqual(st.breach_count, 0)
        st = pl.evaluate(P(lock_mode="off"), 1000, [(100.0, -120.0)], now=100.0)
        self.assertEqual(st.phase, "STOPPED_LOSS")


class TestCooldownUnchanged(unittest.TestCase):
    def test_default_is_cooldown_and_still_pauses(self):
        settles = [(100.0, 60.0), (200.0, -20.0)]
        st = pl.evaluate(P(), 1000, settles, now=200.0)
        self.assertEqual(st.lock_mode, "cooldown")
        self.assertEqual(st.phase, "COOLDOWN")
        self.assertIsNotNone(st.reason)
        self.assertAlmostEqual(st.cooldown_until, 200.0 + 60 * 60)

    def test_reduce_reason_does_not_block_but_cooldown_does(self):
        settles = [(100.0, 60.0), (200.0, -20.0)]
        st = pl.evaluate(P(lock_mode="reduce"), 1000, settles, now=200.0)
        self.assertEqual(st.phase, "REDUCED")
        self.assertIsNone(st.reason)
        stc = pl.evaluate(P(lock_mode="cooldown"), 1000, settles, now=200.0)
        self.assertEqual(stc.phase, "COOLDOWN")
        self.assertTrue(stc.reason)


if __name__ == "__main__":
    unittest.main()


class TestDailyReviewDemote(unittest.TestCase):
    def test_demotes_only_when_applied_and_contribution_negative(self):
        import tempfile
        from pathlib import Path
        from polymarket_bot import rules_lab as rl
        from polymarket_bot.daily_review import drop_losing_rules, should_run_today, run_daily_review
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            rec = rl.enqueue_proposal(d, {
                "name": "skip-loser", "action": "skip",
                "when": {"all": [{"field": "horizon", "op": "eq", "value": "5m"}]},
            }, actor="test", rationale="x")
            rl.set_status(d, rec["id"], "active", actor="test", note="t")
            # 25 applied trades, negative contribution
            rl.save_shadow(d, {rec["id"]: {
                "trades": 25, "applied": 25, "pnl": -40.0, "champ_pnl": 10.0,
            }})
            evs = drop_losing_rules(d, min_applied=20)
            self.assertEqual(evs[0]["action"], "auto_demoted")
            self.assertEqual(rl.get_proposal(d, rec["id"])["status"], "demoted")

            rec2 = rl.enqueue_proposal(d, {
                "name": "skip-new", "action": "skip",
                "when": {"all": [{"field": "horizon", "op": "eq", "value": "15m"}]},
            }, actor="test", rationale="x")
            rl.set_status(d, rec2["id"], "active", actor="test", note="t")
            rl.save_shadow(d, {
                rec["id"]: {"trades": 25, "applied": 25, "pnl": -40.0, "champ_pnl": 10.0},
                rec2["id"]: {"trades": 80, "applied": 5, "pnl": -40.0, "champ_pnl": 10.0},
            })
            evs = drop_losing_rules(d, min_applied=20)
            # rec already demoted; rec2 has only 5 applied → keep
            keep = [e for e in evs if e["id"] == rec2["id"]][0]
            self.assertEqual(keep["action"], "keep")
            self.assertEqual(rl.get_proposal(d, rec2["id"])["status"], "active")


class TestSameDirCap(unittest.TestCase):
    def test_blocks_third_correlated_same_direction(self):
        from datetime import date
        from polymarket_bot.config import load_config
        from polymarket_bot.risk import RiskManager, RiskState
        from polymarket_bot.models import PaperOrder

        cfg = load_config("config.yaml")
        # force the cap regardless of yaml default in tests that load repo yaml
        cfg.raw.setdefault("risk", {})
        cfg.raw["risk"]["max_same_dir_assets"] = 2
        cfg.raw["risk"]["correlated_assets"] = ["btc", "eth", "sol", "xrp"]
        rm = RiskManager(cfg)
        state = RiskState(day=date(2026, 11, 25), starting_day_equity=1000.0)
        def order(asset, side, slug):
            return PaperOrder(
                id=f"{asset}-{side}", ts="2026-11-25T06:00:00-05:00", market_slug=slug,
                asset=asset, horizon="5m", side=side, price=0.6, contracts=10,
                cost_usd=6.0, fee_usd=0.1, model_prob=0.7, edge_after_fees=0.05,
                status="open", window_end="2026-11-25T06:05:00-05:00", price_to_beat=99.0,
            )
        rm.register_open(state, order("btc", "up", "btc-1"))
        rm.register_open(state, order("eth", "up", "eth-1"))
        # third same-dir asset blocked
        reason = rm.allow(state, "sol-1", 6.0, 1000.0, asset="sol", side="up")
        self.assertIsNotNone(reason)
        self.assertIn("same-direction", reason)
        # same asset already open is the one-per-market rule, but a DOWN is allowed
        reason = rm.allow(state, "sol-2", 6.0, 1000.0, asset="sol", side="down")
        self.assertIsNone(reason)
        # cap disabled
        cfg.raw["risk"]["max_same_dir_assets"] = 0
        reason = rm.allow(state, "sol-1", 6.0, 1000.0, asset="sol", side="up")
        self.assertIsNone(reason)

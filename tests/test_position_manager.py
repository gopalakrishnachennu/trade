"""Position manager: EV exits, fills, stale/halt guards, payoff sizing, re-entry."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from polymarket_bot.fees import fee_per_contract, taker_fee_usd
from polymarket_bot.models import Book, BookLevel
from polymarket_bot.position_manager import (
    ExitJournal, ExitParams, ExitRecord, evaluate_exit, loss_budget,
    payoff_ratio, rank_key, reconstruct_bid, shrink_prob, walk_bids,
)
from polymarket_bot.sizing import kelly_fraction, size_order


def book_up(bid=0.70, ask=0.73, bid_sz=100.0, ask_sz=80.0, deeper=None):
    bids = [BookLevel(bid, bid_sz)]
    if deeper:
        bids.extend(BookLevel(p, q) for p, q in deeper)
    return Book(
        slug="cpc-btc-updown-5m-x",
        best_bid=bid, best_ask=ask, long_quote=ask, short_quote=round(1 - bid, 4),
        bid_shares=bid_sz, ask_shares=ask_sz,
        bids=bids, offers=[BookLevel(ask, ask_sz)],
    )


def ev(**kw):
    base = dict(
        contracts=25.0, entry_price=0.80, entry_cost_usd=20.85, entry_p=0.80,
        entry_ts=1000.0, side="up", now_ts=1100.0, model_p=0.80,
        book=book_up(), book_age=0.4, index_age=0.4, seconds_left=200.0,
        peak_bid=0.70, params=ExitParams(policy="ev", shrink=0.0, hysteresis_usd=0.02,
                                         min_hold_seconds=30, p_floor=0.0, p_collapse=0.0,
                                         tp_net=0.0, trail_giveback=0.0, expiry_guard_seconds=0),
        halted=False,
    )
    base.update(kw)
    return evaluate_exit(**base)


class TestWalkBids(unittest.TestCase):
    def test_fees_on_best_bid(self):
        fill = walk_bids([(0.70, 100.0)], 25.0, 0.095)
        self.assertAlmostEqual(fill.contracts, 25.0)
        self.assertAlmostEqual(fill.vwap, 0.70)
        self.assertAlmostEqual(fill.fee_usd, taker_fee_usd(0.095, 25.0, 0.70))
        self.assertAlmostEqual(fill.proceeds_usd, 25 * 0.70 - fill.fee_usd)
        self.assertEqual(fill.leftover, 0.0)

    def test_partial_when_depth_thin(self):
        fill = walk_bids([(0.70, 10.0), (0.68, 5.0)], 25.0, 0.095, assume_full_if_empty_size=False)
        self.assertAlmostEqual(fill.contracts, 15.0)
        self.assertAlmostEqual(fill.leftover, 10.0)
        fee = taker_fee_usd(0.095, 10.0, 0.70) + taker_fee_usd(0.095, 5.0, 0.68)
        self.assertAlmostEqual(fill.fee_usd, fee)
        self.assertAlmostEqual(fill.vwap, (10 * 0.70 + 5 * 0.68) / 15)

    def test_assumes_full_depth_when_size_missing(self):
        fill = walk_bids([(0.70, 0.0)], 25.0, 0.095, assume_full_if_empty_size=True)
        self.assertAlmostEqual(fill.contracts, 25.0)
        self.assertTrue(fill.assumed_full_depth)

    def test_empty_book(self):
        fill = walk_bids([], 25.0, 0.095)
        self.assertEqual(fill.contracts, 0.0)
        self.assertIsNone(fill.vwap)


class TestEvaluateExit(unittest.TestCase):
    def test_hold_when_bid_below_hold_ev(self):
        d = ev(model_p=0.80, book=book_up(bid=0.70))
        # sell_ev ≈ 0.70 - 0.02 = 0.68; hold 0.80; 0.68 < 0.80 + 0.02
        self.assertEqual(d.action, "hold")
        self.assertEqual(d.rule, None)
        self.assertGreater(d.hold_ev, d.sell_ev)

    def test_ev_exit_when_net_bid_beats_hold(self):
        # Cheap bid relative to a collapsed model P.
        d = ev(model_p=0.50, book=book_up(bid=0.70), params=ExitParams(
            policy="ev", shrink=0.0, hysteresis_usd=0.02, min_hold_seconds=30,
            p_floor=0.0, p_collapse=0.0, tp_net=0.0, trail_giveback=0.0, expiry_guard_seconds=0))
        self.assertEqual(d.action, "exit")
        self.assertEqual(d.rule, "ev")
        self.assertGreater(d.sell_ev, d.hold_ev + 0.02 - 1e-9)

    def test_hysteresis_blocks_churn(self):
        # sell_ev just barely above hold_ev should hold.
        # hold=0.62, bid 0.64, fee≈0.095*0.64*0.36≈0.022, sell≈0.618 — below
        # bid 0.66, fee≈0.095*0.66*0.34≈0.021, sell≈0.639; vs hold 0.62 + 0.02 = 0.64 → hold
        d = ev(model_p=0.62, book=book_up(bid=0.66), params=ExitParams(
            policy="ev", shrink=0.0, hysteresis_usd=0.02, min_hold_seconds=30,
            p_floor=0.0, p_collapse=0.0, tp_net=0.0, trail_giveback=0.0, expiry_guard_seconds=0))
        self.assertEqual(d.action, "hold")
        d2 = ev(model_p=0.62, book=book_up(bid=0.70), params=ExitParams(
            policy="ev", shrink=0.0, hysteresis_usd=0.02, min_hold_seconds=30,
            p_floor=0.0, p_collapse=0.0, tp_net=0.0, trail_giveback=0.0, expiry_guard_seconds=0))
        self.assertEqual(d2.action, "exit")

    def test_min_hold(self):
        d = ev(now_ts=1020.0, model_p=0.10, book=book_up(bid=0.90))  # 20s < 30s
        self.assertEqual(d.action, "hold")
        self.assertEqual(d.rule, "min_hold")

    def test_no_bid_holds(self):
        empty = Book(slug="x")
        d = ev(book=empty)
        self.assertEqual(d.action, "hold")
        self.assertEqual(d.rule, "no_bid")

    def test_stale_book_never_exits(self):
        d = ev(model_p=0.10, book=book_up(bid=0.90), book_age=30.0)
        self.assertEqual(d.action, "hold")
        self.assertEqual(d.rule, "stale")
        self.assertTrue(d.stale)

    def test_stale_index_never_exits(self):
        d = ev(model_p=0.10, book=book_up(bid=0.90), index_age=20.0, book_age=0.2)
        self.assertEqual(d.action, "hold")
        self.assertEqual(d.rule, "stale")

    def test_halt_holds_even_if_exit_would_fire(self):
        d = ev(model_p=0.10, book=book_up(bid=0.90), halted=True)
        self.assertEqual(d.action, "hold")
        self.assertEqual(d.rule, "halt")

    def test_take_profit(self):
        # entry cost/ct = 20.85/25 = 0.834; sell at 0.95 net ≈ 0.95-0.0045 ≈ 0.945; profit ~0.11
        d = ev(model_p=0.99, book=book_up(bid=0.95, ask=0.97), params=ExitParams(
            policy="take_profit", shrink=0.0, tp_net=0.08, min_hold_seconds=30,
            p_floor=0.0, p_collapse=0.0, trail_giveback=0.0, expiry_guard_seconds=0, hysteresis_usd=0.02))
        self.assertEqual(d.action, "exit")
        self.assertEqual(d.rule, "take_profit")

    def test_trailing_only_in_profit(self):
        p = ExitParams(policy="trailing", trail_giveback=0.05, min_hold_seconds=30,
                       p_floor=0.0, p_collapse=0.0, tp_net=0.0, expiry_guard_seconds=0, shrink=0.0)
        # peak 0.92, bid now 0.86, still... entry cost 0.834, sell net ~0.84 — maybe slight profit
        d = ev(book=book_up(bid=0.86), peak_bid=0.92, params=p)
        # giveback 0.06 >= 0.05; need in profit. fee at 0.86 ≈ 0.095*0.86*0.14≈0.011, sell=0.849 vs cost 0.834
        self.assertEqual(d.action, "exit")
        self.assertEqual(d.rule, "trailing")
        # same giveback but underwater: entry 0.80 cost 0.834, bid 0.70
        d2 = ev(book=book_up(bid=0.70), peak_bid=0.76, params=p)
        self.assertEqual(d2.action, "hold")

    def test_p_collapse(self):
        p = ExitParams(policy="p_collapse", p_collapse=0.15, p_floor=0.48, min_hold_seconds=30,
                       tp_net=0.0, trail_giveback=0.0, expiry_guard_seconds=0, shrink=0.0)
        d = ev(model_p=0.50, entry_p=0.80, params=p)  # drop 0.30
        self.assertEqual(d.action, "exit")
        self.assertEqual(d.rule, "p_collapse")
        d2 = ev(model_p=0.47, entry_p=0.50, params=p)  # below floor
        self.assertEqual(d2.action, "exit")

    def test_expiry_guard_tightens(self):
        p = ExitParams(policy="expiry", expiry_guard_seconds=75, expiry_hysteresis_usd=0.0,
                       hysteresis_usd=0.05, shrink=0.0, min_hold_seconds=30,
                       p_floor=0.0, p_collapse=0.0, tp_net=0.0, trail_giveback=0.0)
        # 60s left, strike near, sell 0.70-fee ≈ 0.68 vs hold 0.66 → exit with tight hyst
        d = ev(model_p=0.66, book=book_up(bid=0.70), seconds_left=60.0,
               spot=100.0, strike=100.04, vol=1.2, params=p)
        self.assertEqual(d.action, "exit")
        self.assertEqual(d.rule, "expiry_guard")
        # same numbers but 10 minutes left: not in the guard window
        d2 = ev(model_p=0.66, book=book_up(bid=0.70), seconds_left=600.0,
                spot=100.0, strike=100.04, vol=1.2, params=p)
        self.assertEqual(d2.action, "hold")

    def test_shrink_makes_hold_ev_conservative(self):
        self.assertAlmostEqual(shrink_prob(0.80, 0.25), 0.80 * 0.75 + 0.5 * 0.25)
        d = ev(model_p=0.80, params=ExitParams(policy="ev", shrink=0.25, hysteresis_usd=0.02,
                                               min_hold_seconds=30, p_floor=0.0, p_collapse=0.0,
                                               tp_net=0.0, trail_giveback=0.0, expiry_guard_seconds=0))
        self.assertAlmostEqual(d.model_p_adj, 0.725)
        self.assertAlmostEqual(d.hold_ev, 0.725)

    def test_partial_action_when_thin(self):
        thin = book_up(bid=0.90, bid_sz=5.0)
        thin.bids = [BookLevel(0.90, 5.0)]
        d = ev(model_p=0.40, book=thin, params=ExitParams(
            policy="ev", shrink=0.0, hysteresis_usd=0.02, min_hold_seconds=30,
            p_floor=0.0, p_collapse=0.0, tp_net=0.0, trail_giveback=0.0, expiry_guard_seconds=0))
        self.assertEqual(d.action, "partial")
        self.assertAlmostEqual(d.fill.contracts, 5.0)
        self.assertAlmostEqual(d.fill.leftover, 20.0)

    def test_down_side_uses_complementary_bid(self):
        # down bid = 1 - up_ask = 1 - 0.73 = 0.27
        d = ev(side="down", model_p=0.10, book=book_up(bid=0.70, ask=0.73), params=ExitParams(
            policy="ev", shrink=0.0, hysteresis_usd=0.02, min_hold_seconds=30,
            p_floor=0.0, p_collapse=0.0, tp_net=0.0, trail_giveback=0.0, expiry_guard_seconds=0))
        self.assertIsNotNone(d.bid)
        self.assertAlmostEqual(d.bid, 0.27, places=2)


class TestReentry(unittest.TestCase):
    def test_cooldown_and_no_flip(self):
        with tempfile.TemporaryDirectory() as td:
            j = ExitJournal(Path(td) / "exits.jsonl")
            p = ExitParams(reentry_cooldown_seconds=45, reentry_min_edge=0.04)
            j.append(ExitRecord(ts=1000, slug="m1", side="up", reason="ev", pnl_usd=1.0))
            self.assertIn("cooldown", j.reentry_block("m1", "up", 1020, p, edge=0.10) or "")
            self.assertIn("flip-flop", j.reentry_block("m1", "down", 1100, p, edge=0.20) or "")
            self.assertIn("fresh edge", j.reentry_block("m1", "up", 1100, p, edge=0.02) or "")
            self.assertIsNone(j.reentry_block("m1", "up", 1100, p, edge=0.05))
            self.assertIsNone(j.reentry_block("other", "up", 1020, p, edge=0.03))

    def test_shadow_exits_do_not_block(self):
        with tempfile.TemporaryDirectory() as td:
            j = ExitJournal(Path(td) / "exits.jsonl")
            p = ExitParams(reentry_cooldown_seconds=45, reentry_min_edge=0.04)
            j.append(ExitRecord(ts=1000, slug="m1", side="up", reason="ev", pnl_usd=1.0, shadow=True))
            self.assertIsNone(j.reentry_block("m1", "up", 1001, p, edge=0.01))


class TestPayoffAndKelly(unittest.TestCase):
    def test_kelly_uses_true_payoff_ratio(self):
        # f* = (q*W - (1-q)*L) / W, W=1-(p+f), L=p+f
        p, ask, theta = 0.80, 0.75, 0.095
        fpc = fee_per_contract(theta, ask)
        cost = ask + fpc
        win = 1.0 - cost
        edge = p * win - (1 - p) * cost
        self.assertAlmostEqual(kelly_fraction(p, ask, fpc), edge / win)
        # A 40¢ contract with the same 3¢ edge must have a higher payoff ratio.
        self.assertGreater(payoff_ratio(0.40, fee_per_contract(theta, 0.40)),
                           payoff_ratio(0.80, fee_per_contract(theta, 0.80)))

    def test_rank_prefers_better_payoff_at_equal_edge(self):
        theta = 0.095
        a = rank_key(0.04, 0.80, fee_per_contract(theta, 0.80))
        b = rank_key(0.04, 0.45, fee_per_contract(theta, 0.45))
        self.assertLess(b, a)  # lower key sorts first — 45¢ wins

    def test_loss_budget_caps_session_and_bankroll(self):
        # $1,000 bankroll, 2% → $20; session +$50 * 40% → $20; min of those and max_per_bet.
        b = loss_budget(1000, 50, max_per_bet=50, frac_bankroll=0.02,
                        frac_session=0.40, min_cap=8)
        self.assertAlmostEqual(b, 20.0)
        # Early session (small gains): bankroll cap only, never below min_cap.
        b2 = loss_budget(1000, 5, max_per_bet=50, frac_bankroll=0.02,
                         frac_session=0.40, min_cap=8)
        self.assertAlmostEqual(b2, 20.0)
        b3 = loss_budget(100, 0, max_per_bet=50, frac_bankroll=0.02,
                         frac_session=0.40, min_cap=8)
        self.assertAlmostEqual(b3, 8.0)  # 2% of $100 is $2, floored at $8


class TestReconstructBid(unittest.TestCase):
    def test_from_spread_and_from_other_ask(self):
        # up_ask=0.73, spread=0.03 → up_bid=0.70; or from down_ask=0.30
        self.assertAlmostEqual(reconstruct_bid("up", 0.73, 0.03), 0.70)
        self.assertAlmostEqual(reconstruct_bid("up", 0.73, None, other_ask=0.30), 0.70)
        self.assertAlmostEqual(reconstruct_bid("down", 0.30, 0.03), 0.27)
        self.assertIsNone(reconstruct_bid("up", None, None))


if __name__ == "__main__":
    unittest.main()


class TestSizeOrderLossCap(unittest.TestCase):
    def test_payoff_caps_shrink_high_price_bets(self):
        from datetime import datetime, timezone
        from polymarket_bot.config import load_config
        from polymarket_bot.models import Market, Signal
        from polymarket_bot.sizing import size_order

        cfg = load_config("config.yaml")
        cfg.raw.setdefault("sizing", {})["max_loss_per_trade_usd"] = 0   # isolate payoff caps
        cfg.raw.setdefault("exits", {})
        cfg.raw["exits"]["payoff_caps"] = True
        cfg.raw["exits"]["max_loss_frac_bankroll"] = 0.02
        cfg.raw["exits"]["max_loss_frac_session_gain"] = 0.40
        cfg.raw["exits"]["min_loss_cap_usd"] = 8.0
        mkt = Market(
            id="m", slug="cpc-btc-updown-5m-x", question="x", asset="btc", horizon="5m",
            index_symbol="btc", window_start=datetime(2026, 11, 25, 13, 0, tzinfo=timezone.utc),
            window_end=datetime(2026, 11, 25, 13, 5, tzinfo=timezone.utc),
            price_to_beat=100.0, price_decimals=2, fee_coefficient=0.095,
            min_trade_qty=0.01, tick_size=0.01, status="active", active=True, closed=False,
        )
        sig = Signal(
            market_slug=mkt.slug, asset="btc", horizon="5m", side="up",
            model_prob=0.85, ask=0.80, fee_per_contract=fee_per_contract(0.095, 0.80),
            edge_after_fees=0.04, spread=0.02, liquidity_contracts=10_000,
            spot=100.0, price_to_beat=100.0, seconds_remaining=200, annualized_vol=0.4,
            reasons=[], passed=True,
        )
        # $1,000 cash, 2% cap = $20. Uncapped 25 ct @ 0.80 costs ~$20.85 — should shrink.
        cfg_off = load_config("config.yaml")
        cfg_off.raw.setdefault("sizing", {})["max_loss_per_trade_usd"] = 0
        c_off, cost_off, _ = size_order(sig, mkt, cash=1000, cfg=cfg_off)
        c_on, cost_on, _ = size_order(sig, mkt, cash=1000, cfg=cfg, session_pnl=0)
        self.assertGreater(cost_off, 20.0)
        self.assertLessEqual(cost_on, 20.0 + 0.05)
        self.assertLess(c_on, c_off)

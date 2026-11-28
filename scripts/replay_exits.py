#!/usr/bin/env python3
"""Fee-aware walk-forward: hold-to-settle vs exit policies.

Reconstructs bids from stored evaluations (ask + spread, or 1 − other-side ask).
Limitations (printed at the end): no historical depth, throttled cadence
(~seconds to 30s, not a true 1s book), complementary-book assumption.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from polymarket_bot.config import load_config
from polymarket_bot.fees import fee_per_contract, taker_fee_usd
from polymarket_bot.models import Book, BookLevel
from polymarket_bot.position_manager import (
    ExitParams, evaluate_exit, reconstruct_bid, walk_bids, loss_budget,
)
from polymarket_bot.walkforward import eval_csv_paths, load_eval_rows, outcomes_from_rows, to_sig
from polymarket_bot.calibration import unit_pnl
from polymarket_bot import strategies as strat


def _f(x):
    try:
        if x is None or x == "":
            return None
        v = float(x)
        return v if v == v else None
    except (TypeError, ValueError):
        return None


def _ts(row, tz):
    from polymarket_bot.analytics import ts_unix
    return ts_unix(row.get("ts"), tz)


def candidate_trades(name, rows, outcome, settle, stake, min_edge, theta, tz):
    """First-passed tape, $stake notional at the recorded ask, fee-aware."""
    out, seen = [], set()
    for r in rows:
        slug = r.get("market_slug") or ""
        side = (r.get("side") or "").lower()
        if not slug or side not in ("up", "down") or slug not in outcome:
            continue
        t = _ts(r, tz)
        if t is None:
            continue
        st = settle.get(slug)
        if st is None or t >= st:
            continue
        ok, _ = strat.evaluate(name, None, to_sig(r, min_edge), min_edge)
        if not ok:
            continue
        cid = (slug, side)
        if cid in seen:
            continue
        seen.add(cid)
        ask = _f(r.get("ask"))
        q = _f(r.get("model_prob"))
        edge = _f(r.get("edge_after_fees"))
        if ask is None or q is None or ask <= 0 or ask >= 1:
            continue
        pnl, cost, fee = unit_pnl(ask, outcome[slug] == side, theta=theta, stake=stake)
        contracts = stake / ask
        out.append({
            "ts": t, "slug": slug, "side": side, "ask": ask, "model_p": q,
            "edge": edge, "contracts": contracts, "cost": cost, "fee": fee,
            "asset": (r.get("asset") or "").lower(), "horizon": r.get("horizon") or "",
            "hold_pnl": pnl, "won": outcome[slug] == side, "settle_ts": st,
            "vol": _f(r.get("annualized_vol")), "spot": _f(r.get("spot")),
            "strike": _f(r.get("price_to_beat")),
        })
    out.sort(key=lambda x: x["ts"])
    return out


def build_index(rows, tz):
    """slug -> sorted list of snapshots with reconstructed bid for each side."""
    by = defaultdict(list)
    # group near-simultaneous sides for other_ask
    groups = defaultdict(list)
    for r in rows:
        slug = r.get("market_slug") or ""
        t = _ts(r, tz)
        if not slug or t is None:
            continue
        groups[(slug, round(t, 0))].append(r)  # 1s bucket
        by["_raw"].append(1)
    snaps = defaultdict(list)
    for (slug, t_round), grp in groups.items():
        sides = { (r.get("side") or "").lower(): r for r in grp }
        up, down = sides.get("up"), sides.get("down")
        up_ask = _f(up.get("ask")) if up else None
        down_ask = _f(down.get("ask")) if down else None
        spread = _f((up or down or {}).get("spread"))
        t = _ts((up or down), tz)
        rec = {
            "ts": t,
            "up_ask": up_ask, "down_ask": down_ask, "spread": spread,
            "up_bid": reconstruct_bid("up", up_ask, spread, down_ask),
            "down_bid": reconstruct_bid("down", down_ask, spread, up_ask),
            "up_p": _f(up.get("model_prob")) if up else None,
            "down_p": _f(down.get("model_prob")) if down else None,
            "spot": _f((up or down).get("spot")),
            "strike": _f((up or down).get("price_to_beat")),
            "vol": _f((up or down).get("annualized_vol")),
            "sr": _f((up or down).get("seconds_remaining")),
        }
        snaps[slug].append(rec)
    for slug in snaps:
        snaps[slug].sort(key=lambda x: x["ts"])
    return snaps


def book_from_snap(snap, side):
    bid = snap["up_bid"] if side == "up" else snap["down_bid"]
    ask = snap["up_ask"] if side == "up" else snap["down_ask"]
    if bid is None:
        return None
    if side == "up":
        return Book(slug="", best_bid=bid, best_ask=ask or min(0.99, bid + 0.02),
                    long_quote=ask, short_quote=None,
                    bids=[BookLevel(bid, 0.0)], offers=[BookLevel(ask or bid + 0.02, 0.0)])
    # down
    return Book(slug="", best_bid=snap["up_bid"], best_ask=snap["up_ask"],
                long_quote=snap["up_ask"], short_quote=snap["down_ask"],
                bids=[BookLevel(snap["up_bid"] or 0.5, 0.0)] if snap["up_bid"] else [],
                offers=[BookLevel(snap["up_ask"] or 0.5, 0.0)] if snap["up_ask"] else [])


def apply_policy(trades, snaps, params: ExitParams, theta: float):
    pnls, exits, losses, wins = [], 0, [], 0
    for tr in trades:
        series = snaps.get(tr["slug"]) or []
        exited = False
        peak = None
        for snap in series:
            if snap["ts"] < tr["ts"]:
                continue
            if snap["ts"] >= tr["settle_ts"]:
                break
            book = book_from_snap(snap, tr["side"])
            model_p = snap["up_p"] if tr["side"] == "up" else snap["down_p"]
            sr = snap["sr"]
            dec = evaluate_exit(
                contracts=tr["contracts"], entry_price=tr["ask"], entry_cost_usd=tr["cost"],
                entry_p=tr["model_p"], entry_ts=tr["ts"], side=tr["side"],
                now_ts=snap["ts"], model_p=model_p, book=book, book_age=0.0, index_age=0.0,
                seconds_left=sr, spot=snap["spot"], strike=snap["strike"] or tr["strike"],
                vol=snap["vol"] or tr["vol"], peak_bid=peak, params=params, halted=False, theta=theta,
            )
            if dec.peak_bid is not None:
                peak = dec.peak_bid
            if dec.action in ("exit", "partial") and dec.fill and dec.fill.vwap is not None:
                # For replay without depth we assume a full fill at the reconstructed bid.
                fill = walk_bids([(dec.fill.vwap, tr["contracts"])], tr["contracts"], theta)
                pnl = fill.proceeds_usd - tr["cost"]
                pnls.append(pnl)
                exits += 1
                if pnl > 0:
                    wins += 1
                else:
                    losses.append(pnl)
                exited = True
                break
        if not exited:
            pnls.append(tr["hold_pnl"])
            if tr["hold_pnl"] > 0:
                wins += 1
            else:
                losses.append(tr["hold_pnl"])
    return summarize(pnls, exits, wins, losses)


def summarize(pnls, exits, wins, losses):
    n = len(pnls)
    pnl = sum(pnls)
    eq = peak = 0.0
    max_dd = 0.0
    for x in pnls:
        eq += x
        peak = max(peak, eq)
        max_dd = min(max_dd, eq - peak)
    gp = sum(x for x in pnls if x > 0)
    gl = -sum(x for x in pnls if x < 0)
    pf = (gp / gl) if gl > 0 else (999.0 if gp > 0 else None)
    avg_loss = (sum(losses) / len(losses)) if losses else 0.0
    wr = wins / n if n else 0.0
    return {
        "trades": n, "pnl": round(pnl, 2), "pf": None if pf is None else round(pf, 2),
        "max_dd": round(max_dd, 2), "avg_loss": round(avg_loss, 2),
        "win_rate": round(wr, 3), "exits": exits, "wins": wins, "losses": len(losses),
    }


POLICIES = {
    "hold": ExitParams(policy="ev", hysteresis_usd=9.0, min_hold_seconds=1e9,  # never exits
                       shrink=0.0, p_floor=0.0, p_collapse=0.0, tp_net=0.0,
                       trail_giveback=0.0, expiry_guard_seconds=0),
    "ev": ExitParams(policy="ev", shrink=0.25, hysteresis_usd=0.02, min_hold_seconds=30,
                     p_floor=0.0, p_collapse=0.0, tp_net=0.0, trail_giveback=0.0,
                     expiry_guard_seconds=0),
    "ev_tight": ExitParams(policy="ev", shrink=0.25, hysteresis_usd=0.01, min_hold_seconds=30,
                           p_floor=0.0, p_collapse=0.0, tp_net=0.0, trail_giveback=0.0,
                           expiry_guard_seconds=0),
    "ev_tp": ExitParams(policy="combined", shrink=0.25, hysteresis_usd=0.02, min_hold_seconds=30,
                        p_floor=0.0, p_collapse=0.0, tp_net=0.08, trail_giveback=0.0,
                        expiry_guard_seconds=0),
    "ev_trail": ExitParams(policy="combined", shrink=0.25, hysteresis_usd=0.02, min_hold_seconds=30,
                           p_floor=0.0, p_collapse=0.0, tp_net=0.0, trail_giveback=0.05,
                           expiry_guard_seconds=0),
    "p_collapse": ExitParams(policy="p_collapse", shrink=0.0, hysteresis_usd=0.02, min_hold_seconds=30,
                             p_floor=0.48, p_collapse=0.15, tp_net=0.0, trail_giveback=0.0,
                             expiry_guard_seconds=0),
    "combined": ExitParams(policy="combined", shrink=0.25, hysteresis_usd=0.02, min_hold_seconds=30,
                           p_floor=0.48, p_collapse=0.15, tp_net=0.08, trail_giveback=0.05,
                           expiry_guard_seconds=75, expiry_hysteresis_usd=0.0),
    "combined_tight": ExitParams(policy="combined", shrink=0.25, hysteresis_usd=0.01, min_hold_seconds=20,
                                 p_floor=0.50, p_collapse=0.12, tp_net=0.06, trail_giveback=0.04,
                                 expiry_guard_seconds=90, expiry_hysteresis_usd=0.0),
}


def apply_loss_cap(trades, cash0, frac_b, frac_s, min_cap, max_per, theta):
    """Resize each trade so cost <= loss budget; recompute hold PnL (no exits)."""
    import datetime
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")
    session_day = None
    session_pnl = 0.0
    cash = cash0
    out = []
    for tr in trades:
        day = datetime.datetime.fromtimestamp(tr["ts"], ET).date()
        if session_day != day:
            session_day = day
            session_pnl = 0.0
        cap = loss_budget(cash, session_pnl, max_per_bet=max_per,
                          frac_bankroll=frac_b, frac_session=frac_s, min_cap=min_cap)
        ask = tr["ask"]
        fpc = fee_per_contract(theta, ask)
        unit = ask + fpc
        contracts = min(tr["contracts"], cap / unit if unit > 0 else 0)
        if contracts <= 0:
            continue
        fee = taker_fee_usd(theta, contracts, ask)
        cost = contracts * ask + fee
        payout = (contracts if tr["won"] else 0.0)
        pnl = payout - cost
        row = dict(tr)
        row.update(contracts=contracts, cost=cost, fee=fee, hold_pnl=pnl)
        out.append(row)
        session_pnl += pnl
        cash += pnl
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="data")
    ap.add_argument("--stake", type=float, default=10.0)
    args = ap.parse_args()
    cfg = load_config("config.yaml")
    tz = cfg.timezone
    theta = float(cfg.fee_theta)
    data = Path(args.data)
    rows = load_eval_rows(eval_csv_paths(data))
    outcome, settle = outcomes_from_rows(rows, tz)
    snaps = build_index(rows, tz)
    n_bid = sum(1 for s in snaps.values() for x in s if x["up_bid"] or x["down_bid"])
    n_snap = sum(len(v) for v in snaps.values())
    print(f"evals={len(rows)} markets={len(outcome)} snapshots={n_snap} with_bid={n_bid}")
    print("LIMITATIONS: bids reconstructed from ask+spread or 1-other_ask; no depth; "
          "eval cadence is throttled (seconds to ~30s), not a true 1s book. "
          "Full top-of-book recording starts with this deploy (data/quotes.csv).")

    table = []
    for strat_name in ("favorite", "high_conviction"):
        tape = candidate_trades(strat_name, rows, outcome, settle, args.stake, cfg.min_edge, theta, tz)
        print(f"\n=== {strat_name}  n={len(tape)} stake=${args.stake:.0f} ===")
        hold = None
        for pname, params in POLICIES.items():
            res = apply_policy(tape, snaps, params, theta)
            res.update(strategy=strat_name, policy=pname)
            table.append(res)
            flag = ""
            if pname == "hold":
                hold = res
            elif hold:
                flag = f"  dP&L={res['pnl']-hold['pnl']:+.2f}  dDD={res['max_dd']-hold['max_dd']:+.2f}"
            print(f"  {pname:16s} n={res['trades']:4d} pnl={res['pnl']:+8.2f} PF={res['pf']} "
                  f"DD={res['max_dd']:+8.2f} avgL={res['avg_loss']:+7.2f} WR={res['win_rate']:.1%} "
                  f"exits={res['exits']}{flag}")
        # loss-cap on hold, no exits
        capped = apply_loss_cap(tape, 1000.0, 0.02, 0.40, 8.0, 50.0, theta)
        # reuse hold policy (never exits) on resized trades
        res = apply_policy(capped, snaps, POLICIES["hold"], theta)
        res.update(strategy=strat_name, policy="hold+loss_cap")
        table.append(res)
        flag = f"  dP&L={res['pnl']-hold['pnl']:+.2f}  dDD={res['max_dd']-hold['max_dd']:+.2f}" if hold else ""
        print(f"  {'hold+loss_cap':16s} n={res['trades']:4d} pnl={res['pnl']:+8.2f} PF={res['pf']} "
              f"DD={res['max_dd']:+8.2f} avgL={res['avg_loss']:+7.2f} WR={res['win_rate']:.1%} "
              f"exits={res['exits']}{flag}")

    Path("/tmp/exit_replay.json").write_text(json.dumps(table, indent=2))
    print("\nwrote /tmp/exit_replay.json")


if __name__ == "__main__":
    main()

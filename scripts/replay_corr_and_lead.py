#!/usr/bin/env python3
"""Replay a same-direction exposure cap and a BTC-lead skip on the fee-aware tape.

    PYTHONPATH=src .venv/bin/python scripts/replay_corr_and_lead.py --all --data data
"""
from __future__ import annotations

import argparse, math, sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from polymarket_bot import patterns as pat  # noqa: E402
from polymarket_bot import rules_lab as rl  # noqa: E402
from polymarket_bot.analytics import ts_unix  # noqa: E402
from polymarket_bot.config import load_config  # noqa: E402
from polymarket_bot.walkforward import (  # noqa: E402
    DEFAULT_STAKE, eval_csv_paths, f, load_eval_rows, outcomes_from_rows, pf_and_dd,
)
import importlib.util as _iu
_spec = _iu.spec_from_file_location('replay_lock_modes', Path(__file__).resolve().parent / 'replay_lock_modes.py')
_mod = _iu.module_from_spec(_spec); _spec.loader.exec_module(_mod)
candidate_trades = _mod.candidate_trades


def btc_path(rows, tz):
    pts = []
    for r in rows:
        if (r.get("asset") or "").lower() != "btc":
            continue
        t, px = ts_unix(r.get("ts"), tz), f(r.get("spot"))
        if t is not None and px and px > 0:
            pts.append((t, px))
    pts.sort()
    # unique last px per second
    out = []
    last_t = None
    for t, px in pts:
        it = int(t)
        if last_t == it:
            out[-1] = (it, px)
        else:
            out.append((it, px))
            last_t = it
    return out


def btc_ret(path, t, lag_s):
    """Log return of BTC over [t-lag, t], or None if coverage is missing."""
    if not path:
        return None
    t1, t0 = int(t), int(t) - int(lag_s)
    # binary search
    def px_at(tt):
        lo, hi = 0, len(path) - 1
        best = None
        while lo <= hi:
            mid = (lo + hi) // 2
            if path[mid][0] <= tt:
                best = path[mid]
                lo = mid + 1
            else:
                hi = mid - 1
        return best
    a, b = px_at(t0), px_at(t1)
    if not a or not b or a[1] <= 0 or b[1] <= 0:
        return None
    if b[0] - a[0] < 0.5 * lag_s:  # insufficient span
        return None
    return math.log(b[1] / a[1])


def summarize(pnls):
    pf, dd = pf_and_dd(pnls)
    n = len(pnls)
    wins = sum(1 for x in pnls if x > 0)
    return {"trades": n, "wins": wins, "win_rate": (wins / n) if n else 0.0,
            "pnl": sum(pnls), "pf": pf, "max_dd": dd}


def apply_cap(trades, cap):
    """Drop a trade if `cap` same-direction positions (distinct assets) are already open."""
    open_pos = []  # (settle_ts, side, asset)
    pnls, skipped = [], 0
    for tr in trades:
        t = tr["ts"]
        open_pos = [p for p in open_pos if p[0] > t]
        same = {p[2] for p in open_pos if p[1] == tr["side"]}
        if tr["asset"] not in same and len(same) >= cap:
            skipped += 1
            continue
        pnls.append(tr["unit_pnl"])
        open_pos.append((tr["settle_ts"], tr["side"], tr["asset"]))
    out = summarize(pnls)
    out["skipped"] = skipped
    return out


def apply_lead_skip(trades, path, lag_s, thresh=0.0, only_non_btc=True):
    """Skip if signed BTC lead mom (aligned to trade side) is below thresh."""
    pnls, skipped, used, missing = [], 0, 0, 0
    for tr in trades:
        if only_non_btc and tr["asset"] == "btc":
            pnls.append(tr["unit_pnl"])
            continue
        ret = btc_ret(path, tr["ts"], lag_s)
        if ret is None:
            missing += 1
            pnls.append(tr["unit_pnl"])
            continue
        used += 1
        sign = 1.0 if tr["side"] == "up" else -1.0
        signed = ret * sign
        if signed < thresh:
            skipped += 1
            continue
        pnls.append(tr["unit_pnl"])
    out = summarize(pnls)
    out.update(skipped=skipped, used=used, missing=missing, lag_s=lag_s, thresh=thresh)
    return out


def oos_split(trades):
    mid = len(trades) // 2
    return trades[:mid], trades[mid:]


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="data")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--stake", type=float, default=DEFAULT_STAKE)
    a = ap.parse_args(argv)
    cfg = load_config(a.config)
    data_dir = Path(a.data)
    paths = eval_csv_paths(data_dir) if a.all else [data_dir / "evaluations.csv"]
    rows = load_eval_rows([p for p in paths if Path(p).exists()])
    outcome, settle = outcomes_from_rows(rows, cfg.timezone)
    tick_paths = pat.paths_from_eval_rows(rows, cfg.timezone)
    rules = [r for r in rl.active_rules(data_dir)]
    path = btc_path(rows, cfg.timezone)
    print(f"{len(rows)} rows, btc path points={len(path)}")

    for name in ("favorite", "high_conviction"):
        use_rules = [r for r in rules if rl.rule_applies_to_strategy(r, name)]
        tape = candidate_trades(
            name, rows, outcome, settle, stake=a.stake, min_edge=cfg.min_edge,
            theta=cfg.fee_theta, tz_name=cfg.timezone, pattern_mode="off", rules=use_rules,
            paths=tick_paths, min_samples=cfg.pattern_min_samples,
            prior_strength=cfg.pattern_prior_strength, skip_ev=cfg.pattern_skip_ev_threshold,
        )
        base = summarize([t["unit_pnl"] for t in tape])
        print(f"\n{name} baseline  n={base['trades']} pnl={base['pnl']:+.2f} PF={base['pf']} DD={base['max_dd']:+.2f}")
        print(f"  {'policy':28} {'trades':>6} {'pnl':>9} {'PF':>6} {'maxDD':>8}  skipped")
        print(f"  {'none (current)':28} {base['trades']:6d} {base['pnl']:+9.2f} {base['pf']:>6} {base['max_dd']:+8.2f}  0")
        for cap in (1, 2, 3):
            res = apply_cap(tape, cap)
            d = res["pnl"] - base["pnl"]
            dd = res["max_dd"] - base["max_dd"]
            print(f"  max {cap} same-dir assets       {res['trades']:6d} {res['pnl']:+9.2f} {res['pf']:>6} {res['max_dd']:+8.2f}  "
                  f"{res['skipped']:3d}  Δpnl={d:+.2f} ΔDD={dd:+.2f}")
        for lag in (5, 10, 15, 30):
            for thresh in (0.0, -0.0002, -0.0005):
                res = apply_lead_skip(tape, path, lag, thresh=thresh)
                d = res["pnl"] - base["pnl"]
                dd = res["max_dd"] - base["max_dd"]
                # OOS half
                _, oos_t = oos_split(tape)
                oos_base = summarize([t["unit_pnl"] for t in oos_t])
                oos = apply_lead_skip(oos_t, path, lag, thresh=thresh)
                flag = ""
                if d > 1 and res["max_dd"] >= base["max_dd"] - 1 and (oos["pnl"] - oos_base["pnl"]) > 0:
                    flag = "  << beats IS+OOS"
                print(f"  skip btc_lead {lag:2d}s < {thresh:<7} {res['trades']:6d} {res['pnl']:+9.2f} {res['pf']:>6} {res['max_dd']:+8.2f}  "
                      f"{res['skipped']:3d}  Δpnl={d:+.2f} ΔDD={dd:+.2f}  OOS Δ={oos['pnl']-oos_base['pnl']:+.2f}{flag}")

        # 1h trend skip: skip 5m trades whose 1h signed return is against the side
        # (computed from btc path for all assets as a market-wide 1h, and from own asset if we had it)
        def h1_skip(trades, lag=3600, only_5m=True):
            pnls, skipped = [], 0
            for tr in trades:
                if only_5m and tr.get("horizon") != "5m":
                    pnls.append(tr["unit_pnl"]); continue
                ret = btc_ret(path, tr["ts"], lag)
                if ret is None:
                    pnls.append(tr["unit_pnl"]); continue
                sign = 1.0 if tr["side"] == "up" else -1.0
                if ret * sign < 0:
                    skipped += 1
                    continue
                pnls.append(tr["unit_pnl"])
            out = summarize(pnls); out["skipped"] = skipped
            return out
        res = h1_skip(tape)
        d = res["pnl"] - base["pnl"]
        _, oos_t = oos_split(tape)
        oos_base = summarize([t["unit_pnl"] for t in oos_t])
        oos = h1_skip(oos_t)
        print(f"  skip 5m against BTC 1h trend {res['trades']:6d} {res['pnl']:+9.2f} {res['pf']:>6} {res['max_dd']:+8.2f}  "
              f"{res['skipped']:3d}  Δpnl={d:+.2f} ΔDD={res['max_dd']-base['max_dd']:+.2f}  "
              f"OOS Δ={oos['pnl']-oos_base['pnl']:+.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

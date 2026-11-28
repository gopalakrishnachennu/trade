#!/usr/bin/env python3
"""Fee-aware lock-mode replay and post-breach clustering.

    PYTHONPATH=src .venv/bin/python scripts/replay_lock_modes.py --all --data data
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from polymarket_bot import patterns as pat  # noqa: E402
from polymarket_bot import rules_lab as rl  # noqa: E402
from polymarket_bot import strategies as strat  # noqa: E402
from polymarket_bot.analytics import DEFAULT_TZ, ts_unix  # noqa: E402
from polymarket_bot.bandit import compose_learning  # noqa: E402
from polymarket_bot.calibration import unit_pnl  # noqa: E402
from polymarket_bot.config import load_config  # noqa: E402
from polymarket_bot.profit_lock import LockParams, evaluate as eval_lock  # noqa: E402
from polymarket_bot.risk import trailing_hwm_state, window_start_ts  # noqa: E402
from polymarket_bot.walkforward import (  # noqa: E402
    DEFAULT_STAKE, DEFAULT_THETA, eval_csv_paths, f, load_eval_rows,
    outcomes_from_rows, pf_and_dd, to_sig,
)

POLICIES = [
    ("cooldown", dict(lock_mode="cooldown")),
    ("reduce_50_25", dict(lock_mode="reduce", reduce_mults=(0.5, 0.25), reduce_min_mult=0.25)),
    ("reduce_50_50", dict(lock_mode="reduce", reduce_mults=(0.5, 0.5), reduce_min_mult=0.5)),
    ("reduce_25_25", dict(lock_mode="reduce", reduce_mults=(0.25, 0.25), reduce_min_mult=0.25)),
    ("off", dict(lock_mode="off")),
]


def _params(lock_kw: dict) -> LockParams:
    return LockParams(
        mode="profit_lock", target_pct=0.05, loss_limit_pct=0.10,
        lock_ratio=0.70, locked_size_mult=0.5, adaptive=False,
        max_breaches=3, cooldown_minutes=(60, 120, 240),
        **lock_kw,
    )


def candidate_trades(
    name: str, rows, outcome, settle, *, stake, min_edge, theta, tz_name,
    pattern_mode="off", rules=None, paths=None, min_samples=20, prior_strength=10.0, skip_ev=-0.02,
) -> list[dict]:
    """Fee-aware first-passed would-trades with no risk lock applied (size 1.0)."""
    store = pat.PatternStore(prior_strength=prior_strength)
    if paths is None:
        paths = pat.paths_from_eval_rows(rows, tz_name)
    scoped = [r for r in (rules or []) if rl.rule_applies_to_strategy(r, name)]
    taken, pending, out = set(), [], []

    def flush(t_now):
        nonlocal pending
        ready, still = [], []
        for s_ts, rec in pending:
            (ready if s_ts <= t_now else still).append((s_ts, rec))
        ready.sort(key=lambda x: x[0])
        for _, rec in ready:
            store.update_trade(rec["feats"], order_id=rec["oid"], pnl_usd=rec["pnl"],
                               cost_usd=rec["cost"], outcome=rec["outcome"])
        pending = still

    for i, r in enumerate(rows):
        t_row = ts_unix(r.get("ts"), tz_name)
        if t_row is None:
            continue
        flush(t_row)
        slug, side = r.get("market_slug") or "", r.get("side") or ""
        key = (slug, side)
        if key in taken or slug not in outcome:
            continue
        ok, _ = strat.evaluate(name, None, to_sig(r, min_edge), min_edge)
        if not ok:
            continue
        taken.add(key)
        ask = f(r.get("ask"))
        if not ask or ask <= 0 or ask >= 1:
            continue
        sr = f(r.get("seconds_remaining")) or 0.0
        s_ts = settle.get(slug) or (t_row + sr)
        feats = pat.extract_features(r, ts=t_row, tz_name=tz_name, strategy=name, ticks=paths.get(slug) or [])
        dec = store.evaluate(feats, mode=pattern_mode, min_samples=min_samples, skip_ev_threshold=skip_ev)
        rule_dec = rl.apply_active_rules(scoped, feats)
        composed = compose_learning(dec, None, rule_dec, pattern_mode=pattern_mode,
                                    bandit_mode="off", rules_mode="active" if scoped else "off")
        if not composed.get("passed", True):
            continue
        won = outcome[slug] == side
        m = float(composed.get("mult") or 1.0)
        pnl, cost, _fee = unit_pnl(ask, won, theta=theta, stake=stake * m)
        rec = {
            "ts": t_row, "settle_ts": s_ts, "slug": slug, "side": side,
            "asset": (r.get("asset") or "").lower(), "horizon": r.get("horizon"),
            "ask": ask, "won": won, "unit_pnl": pnl, "unit_cost": cost,
            "feats": feats,
        }
        out.append(rec)
        pending.append((s_ts, {
            "feats": feats, "oid": f"lk-{name}-{i}", "pnl": pnl, "cost": cost,
            "outcome": "win" if won else "loss",
        }))
    flush(float("inf"))
    out.sort(key=lambda x: x["ts"])
    return out


def apply_lock(trades: list[dict], params: LockParams, *, start_cash=1000.0,
               rolling_guard=True, tz_name=DEFAULT_TZ, window_mode="calendar_day") -> dict:
    pending: list[tuple[float, float]] = []
    all_settles: list[tuple[float, float]] = []
    pnls: list[float] = []
    wins = 0
    blocked = blocked_cd = blocked_stop = blocked_guard = 0
    entries = defaultdict(int)
    sizes: list[float] = []
    halted = False

    def flush(t_now: float) -> None:
        nonlocal pending
        ready, still = [], []
        for s_ts, pnl in pending:
            (ready if s_ts <= t_now else still).append((s_ts, pnl))
        ready.sort(key=lambda x: x[0])
        all_settles.extend(ready)
        pending = still

    for tr in trades:
        t_row = tr["ts"]
        flush(t_row)
        if halted:
            blocked += 1
            blocked_guard += 1
            continue
        if rolling_guard:
            g = trailing_hwm_state(all_settles, start_cash, t_row, lookback_hours=24.0, drawdown_pct=0.10)
            if g["triggered"]:
                halted = True
                blocked += 1
                blocked_guard += 1
                continue
        ws = window_start_ts(t_row, tz_name, window_mode, 24.0)
        prior = sum(p for t, p in all_settles if t < ws)
        start_eq = max(1.0, start_cash + prior)
        session = [(t, p) for t, p in all_settles if t >= ws]
        st = eval_lock(params, start_eq, session, now=t_row)
        if st.phase == "COOLDOWN" or str(st.phase).startswith("STOPPED"):
            blocked += 1
            if st.phase == "COOLDOWN":
                blocked_cd += 1
            else:
                blocked_stop += 1
            continue
        size = float(st.size_mult or 1.0)
        entries[st.phase] += 1
        sizes.append(size)
        pnl = tr["unit_pnl"] * size
        pnls.append(pnl)
        if pnl > 0:
            wins += 1
        pending.append((tr["settle_ts"], pnl))

    flush(float("inf"))
    n = len(pnls)
    tot = sum(pnls)
    pf, dd = pf_and_dd(pnls)
    return {
        "trades": n, "wins": wins, "win_rate": (wins / n) if n else 0.0,
        "pnl": tot, "pf": pf, "max_dd": dd, "blocked": blocked,
        "blocked_cooldown": blocked_cd, "blocked_session": blocked_stop,
        "blocked_guard": blocked_guard, "entries": dict(entries),
        "avg_size": (sum(sizes) / len(sizes)) if sizes else 0.0,
        "pnls": pnls,
    }


def autocorr(xs: list[float], max_lag: int = 20) -> list[dict]:
    n = len(xs)
    if n < max_lag + 5:
        return []
    mu = sum(xs) / n
    var = sum((x - mu) ** 2 for x in xs) / n
    if var <= 1e-18:
        return [{"lag": k, "corr": None, "n": n - k} for k in range(1, max_lag + 1)]
    out = []
    for k in range(1, max_lag + 1):
        s = sum((xs[i] - mu) * (xs[i + k] - mu) for i in range(n - k))
        r = (s / (n - k)) / var
        # Fisher / approx se
        se = 1.0 / math.sqrt(max(1, n - k))
        out.append({"lag": k, "corr": r, "se": se, "n": n - k, "sig95": abs(r) > 1.96 * se})
    return out


def breach_windows(trades: list[dict], params: LockParams, *, hours=(1.0, 2.0),
                   start_cash=1000.0, tz_name=DEFAULT_TZ) -> dict:
    """P&L of unlocked tape trades that fall 0..H hours after a cooldown-policy floor breach."""
    # Replay cooldown on the unlocked (size-1) PnL stream to timestamp breaches.
    pending, all_settles, breaches = [], [], []
    def flush(t_now):
        nonlocal pending
        ready, still = [], []
        for s_ts, pnl in pending:
            (ready if s_ts <= t_now else still).append((s_ts, pnl))
        ready.sort(key=lambda x: x[0])
        all_settles.extend(ready)
        pending = still

    last_count = 0
    for tr in trades:
        flush(tr["ts"])
        ws = window_start_ts(tr["ts"], tz_name, "calendar_day", 24.0)
        prior = sum(p for t, p in all_settles if t < ws)
        start_eq = max(1.0, start_cash + prior)
        session = [(t, p) for t, p in all_settles if t >= ws]
        st = eval_lock(params, start_eq, session, now=tr["ts"])
        if st.breach_count > last_count:
            # breach happened at the last settlement at or before now; use trade time
            breaches.append(tr["ts"])
            last_count = st.breach_count
        pending.append((tr["settle_ts"], tr["unit_pnl"]))
        # reset count at session boundary
        if session and session[0][0] >= ws and last_count and not any(b >= ws for b in breaches[-last_count:]):
            last_count = st.breach_count
    flush(float("inf"))

    by_h = {}
    all_pnl = [t["unit_pnl"] for t in trades]
    base_mean = sum(all_pnl) / len(all_pnl) if all_pnl else 0.0
    for h in hours:
        inside, outside = [], []
        for tr in trades:
            in_win = any(0 < tr["ts"] - b <= h * 3600 for b in breaches)
            (inside if in_win else outside).append(tr["unit_pnl"])
        def _summ(xs):
            n = len(xs)
            tot = sum(xs)
            wins = sum(1 for x in xs if x > 0)
            return {"n": n, "pnl": tot, "avg": (tot / n) if n else 0.0, "win_rate": (wins / n) if n else 0.0}
        by_h[h] = {
            "breaches": len(breaches),
            "after": _summ(inside),
            "other": _summ(outside),
            "delta_avg": (_summ(inside)["avg"] - _summ(outside)["avg"]) if inside and outside else None,
        }
    by_h["baseline_avg"] = base_mean
    by_h["breach_count"] = len(breaches)
    return by_h


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="data")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--stake", type=float, default=DEFAULT_STAKE)
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)

    cfg = load_config(a.config)
    data_dir = Path(a.data)
    paths = eval_csv_paths(data_dir) if a.all else (
        [data_dir / "evaluations.csv"] if (data_dir / "evaluations.csv").exists() else []
    )
    rows = load_eval_rows(paths)
    outcome, settle = outcomes_from_rows(rows, cfg.timezone)
    tick_paths = pat.paths_from_eval_rows(rows, cfg.timezone)
    rules = rl.active_rules(data_dir)
    print(f"{len(rows)} rows, {len(outcome)} markets, {len(rules)} active rules, stake=${a.stake:.2f}")

    # Live config: favorite, pattern shadow → treat as off, rules do not apply to favorite.
    strategies = ["favorite", "high_conviction", "baseline", "late_window"]
    results = {"clustering": {}, "policies": []}

    # Clustering on unlocked favorite tape (the live book)
    fav = candidate_trades(
        "favorite", rows, outcome, settle, stake=a.stake, min_edge=cfg.min_edge,
        theta=cfg.fee_theta, tz_name=cfg.timezone, pattern_mode="off", rules=[],
        paths=tick_paths, min_samples=cfg.pattern_min_samples,
        prior_strength=cfg.pattern_prior_strength, skip_ev=cfg.pattern_skip_ev_threshold,
    )
    signs = [1.0 if t["won"] else -1.0 for t in fav]
    pnls = [t["unit_pnl"] for t in fav]
    ac_sign = autocorr(signs, 20)
    ac_pnl = autocorr(pnls, 20)
    cluster = breach_windows(fav, _params(dict(lock_mode="cooldown")))
    results["clustering"] = {
        "n": len(fav),
        "autocorr_sign": ac_sign,
        "autocorr_pnl": ac_pnl,
        "post_breach": cluster,
    }
    print(f"\nClustering on unlocked favorite tape: n={len(fav)}")
    print("  lag-k autocorrelation of win/loss signs (sig at 95% if |r| > 1.96 se):")
    for row in ac_sign[:10]:
        flag = " *" if row.get("sig95") else ""
        print(f"    lag {row['lag']:2d}  r={row['corr']:+.3f}  se={row['se']:.3f}{flag}")
    print("  lag-k autocorrelation of trade P&L:")
    for row in ac_pnl[:10]:
        flag = " *" if row.get("sig95") else ""
        r = row["corr"]
        print(f"    lag {row['lag']:2d}  r={r:+.3f}  se={row['se']:.3f}{flag}" if r is not None else f"    lag {row['lag']}")
    print("  trades in the 1–2h after a (cooldown-policy) floor breach vs others:")
    for h, rec in cluster.items():
        if not isinstance(rec, dict) or "after" not in rec:
            continue
        a_, o = rec["after"], rec["other"]
        print(f"    {h:g}h window  breaches={rec['breaches']}  "
              f"after n={a_['n']} avg={a_['avg']:+.3f} wr={a_['win_rate']:.1%} pnl={a_['pnl']:+.2f}  |  "
              f"other n={o['n']} avg={o['avg']:+.3f} wr={o['win_rate']:.1%}  Δavg={rec['delta_avg']}")

    print(f"\n{'strategy':16} {'policy':16} {'trades':>6} {'win%':>6} {'pnl':>9} {'PF':>6} {'maxDD':>8}  "
          f"{'blocked':>7} {'cd':>4} {'stop':>4} {'guard':>5} {'avgSz':>5}")
    for name in strategies:
        pmode = "off"
        use_rules = [r for r in rules if rl.rule_applies_to_strategy(r, name)]
        tape = candidate_trades(
            name, rows, outcome, settle, stake=a.stake, min_edge=cfg.min_edge,
            theta=cfg.fee_theta, tz_name=cfg.timezone, pattern_mode=pmode, rules=use_rules,
            paths=tick_paths, min_samples=cfg.pattern_min_samples,
            prior_strength=cfg.pattern_prior_strength, skip_ev=cfg.pattern_skip_ev_threshold,
        )
        for tag, kw in POLICIES:
            res = apply_lock(tape, _params(kw))
            slim = {"strategy": name, "policy": tag, **{k: v for k, v in res.items() if k != "pnls"}}
            results["policies"].append(slim)
            print(f"{name:16} {tag:16} {res['trades']:6d} {res['win_rate']*100:5.1f}% "
                  f"{res['pnl']:+9.2f} {res['pf']:>6} {res['max_dd']:+8.2f}  "
                  f"{res['blocked']:7d} {res['blocked_cooldown']:4d} {res['blocked_session']:4d} "
                  f"{res['blocked_guard']:5d} {res['avg_size']:5.2f}")

    if a.out:
        Path(a.out).write_text(json.dumps(results, indent=2, default=str))
        print("wrote", a.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

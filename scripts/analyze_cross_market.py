#!/usr/bin/env python3
"""Cross-asset lead/lag, same-window outcome correlation, and 1h→5m information.

    PYTHONPATH=src .venv/bin/python scripts/analyze_cross_market.py --all --data data
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from polymarket_bot.analytics import DEFAULT_TZ, ts_unix  # noqa: E402
from polymarket_bot.config import load_config  # noqa: E402
from polymarket_bot.walkforward import eval_csv_paths, f, load_eval_rows, outcomes_from_rows  # noqa: E402

ASSETS = ("btc", "eth", "sol", "xrp")
LAGS_SEC = (5, 10, 15, 30, 60, 90, 120)
GRID = 5  # seconds


def pearson(xs, ys):
    n = min(len(xs), len(ys))
    if n < 10:
        return None, n
    xs, ys = xs[:n], ys[:n]
    mx = sum(xs) / n
    my = sum(ys) / n
    vx = sum((x - mx) ** 2 for x in xs)
    vy = sum((y - my) ** 2 for y in ys)
    if vx <= 1e-18 or vy <= 1e-18:
        return None, n
    c = sum((xs[i] - mx) * (ys[i] - my) for i in range(n))
    r = c / math.sqrt(vx * vy)
    se = math.sqrt(max(0.0, (1 - r * r) / max(1, n - 2)))
    return {"r": r, "n": n, "se": se, "sig95": abs(r) > 1.96 * se and n >= 30}, n


def series_from_evals(rows, tz_name):
    # last spot per integer second per asset
    raw = {a: {} for a in ASSETS}
    for r in rows:
        a = (r.get("asset") or "").lower()
        if a not in raw:
            continue
        spot = f(r.get("spot"))
        t = ts_unix(r.get("ts"), tz_name)
        if spot is None or t is None or spot <= 0:
            continue
        raw[a][int(t)] = spot
    # regular 5s grid from the overlapping span
    spans = []
    for a in ASSETS:
        if raw[a]:
            ts = sorted(raw[a])
            spans.append((ts[0], ts[-1], len(ts)))
    if not spans:
        return {}, {}
    t0 = max(s[0] for s in spans)
    t1 = min(s[1] for s in spans)
    grid = list(range(t0, t1 + 1, GRID))
    # forward-fill
    series = {}
    for a in ASSETS:
        times = sorted(raw[a])
        if not times:
            continue
        out, i, last = [], 0, raw[a][times[0]]
        for g in grid:
            while i + 1 < len(times) and times[i + 1] <= g:
                i += 1
                last = raw[a][times[i]]
            out.append(last if times[i] <= g else None)
        series[a] = out
    returns = {}
    for a, px in series.items():
        rets = []
        for i in range(1, len(px)):
            if px[i] and px[i - 1] and px[i - 1] > 0:
                rets.append(math.log(px[i] / px[i - 1]))
            else:
                rets.append(0.0)
        returns[a] = rets
    return series, returns


def lag_corr(returns, leader="btc"):
    """corr( follower[t], leader[t-lag] ) for lag in bars (GRID seconds)."""
    out = {}
    lead = returns.get(leader) or []
    n = len(lead)
    half = n // 2
    for fol in ASSETS:
        if fol == leader or fol not in returns:
            continue
        y = returns[fol]
        rows = []
        for lag_s in LAGS_SEC:
            lag = max(1, int(round(lag_s / GRID)))
            if n < lag + 40:
                continue
            x = lead[:-lag]
            z = y[lag:]
            is_, _ = pearson(x[:half], z[:half])
            oos, _ = pearson(x[half:], z[half:])
            all_, _ = pearson(x, z)
            rows.append({
                "lag_sec": lag_s, "lag_bars": lag,
                "in_sample": is_, "out_of_sample": oos, "all": all_,
            })
        out[fol] = rows
    return out


def same_window_outcomes(rows, outcome, settle, tz_name):
    """Joint settled outcomes for the same horizon and nearly the same window end."""
    # window_end ≈ settle_ts or ts+seconds_remaining
    buckets = defaultdict(dict)  # (horizon, window_end_rounded) -> {asset: side_won}
    for r in rows:
        a = (r.get("asset") or "").lower()
        hz = r.get("horizon") or ""
        slug = r.get("market_slug") or ""
        if a not in ASSETS or slug not in outcome:
            continue
        t = ts_unix(r.get("ts"), tz_name)
        sr = f(r.get("seconds_remaining"))
        end = settle.get(slug) or ((t + sr) if t is not None and sr is not None else None)
        if end is None:
            continue
        # bucket to 30s so slightly offset windows still group
        key = (hz, int(round(end / 30.0) * 30))
        won_up = outcome[slug] == "up"
        # record the realized direction (up=1, down=0) once per asset
        buckets[key][a] = 1 if won_up else 0
    # pairwise corr of direction, and P(all same)
    pairs = {(a, b): {"xs": [], "ys": []} for i, a in enumerate(ASSETS) for b in ASSETS[i + 1:]}
    n_windows = defaultdict(int)
    agree4 = defaultdict(lambda: [0, 0])  # [n, n_all_same]
    for (hz, _), dirs in buckets.items():
        if len(dirs) < 2:
            continue
        n_windows[hz] += 1
        if len(dirs) >= 3:
            vals = list(dirs.values())
            agree4[hz][0] += 1
            if all(v == vals[0] for v in vals):
                agree4[hz][1] += 1
        for (a, b), rec in pairs.items():
            if a in dirs and b in dirs:
                rec["xs"].append(dirs[a])
                rec["ys"].append(dirs[b])
    result = {"n_windows": dict(n_windows), "pairwise": {}, "all_agree": {}}
    for (a, b), rec in pairs.items():
        stats, n = pearson(rec["xs"], rec["ys"])
        result["pairwise"][f"{a}-{b}"] = {"n": n, **(stats or {})}
    for hz, (n, k) in agree4.items():
        result["all_agree"][hz] = {"n": n, "all_same": k, "pct": (k / n) if n else 0.0}
    return result


def h1_vs_5m(rows, outcome, settle, returns_grid, grid_start, tz_name):
    """Does the last ~1h log-return of an asset predict the next 5m Up/Down outcome?"""
    # returns_grid is 5s bars; 1h = 720 bars
    lookback = int(3600 / GRID)
    by_asset = defaultdict(list)  # list of (signed_h1, won_if_up)
    # one first-passed 5m row per slug
    seen = set()
    for r in rows:
        hz = r.get("horizon") or ""
        if hz != "5m":
            continue
        a = (r.get("asset") or "").lower()
        slug = r.get("market_slug") or ""
        if a not in ASSETS or slug not in outcome or slug in seen:
            continue
        t = ts_unix(r.get("ts"), tz_name)
        if t is None or grid_start is None:
            continue
        idx = int((int(t) - grid_start) / GRID) - 1  # last completed bar
        rets = returns_grid.get(a) or []
        if idx < lookback or idx >= len(rets):
            continue
        h1 = sum(rets[idx - lookback:idx])
        if abs(h1) < 1e-12:
            continue
        seen.add(slug)
        won_up = 1 if outcome[slug] == "up" else 0
        by_asset[a].append((h1, won_up, outcome[slug] == ("up" if h1 > 0 else "down")))

    out = {}
    for a, recs in by_asset.items():
        recs.sort(key=lambda x: x[0])  # not time; we'll also split by order of appearance
        # use original order = already time-ish because rows are sorted
        n = len(recs)
        half = n // 2
        def summ(part):
            if not part:
                return None
            agree = sum(1 for _, _, ok in part if ok)
            # corr(sign(h1), 2*won_up-1)
            xs = [1.0 if h > 0 else -1.0 for h, _, _ in part]
            ys = [1.0 if w else -1.0 for _, w, _ in part]
            stats, _ = pearson(xs, ys)
            return {"n": len(part), "agree": agree, "agree_pct": agree / len(part), "corr": stats}
        # recs was collected in row order (time)
        out[a] = {"all": summ(recs), "in_sample": summ(recs[:half]), "out_of_sample": summ(recs[half:])}
    return out


def concentration_from_ledger(data_dir: Path, tz_name: str):
    """How often were 2+ same-direction positions open across assets at once, and their P&L."""
    import sqlite3
    db = Path(data_dir) / "paper_trades.sqlite"
    if not db.exists():
        return {"error": "no ledger"}
    con = sqlite3.connect(str(db))
    cols = [r[1] for r in con.execute("pragma table_info(paper_orders)")]
    need = {"ts", "status", "side", "asset", "horizon", "pnl_usd", "window_end", "market_slug"}
    if not need.issubset(set(cols)):
        con.close()
        return {"error": f"unexpected schema {cols}"}
    rows = list(con.execute(
        "select ts, status, side, asset, horizon, pnl_usd, window_end, market_slug from paper_orders "
        "where status in ('open','settled','flattened')"
    ))
    con.close()
    # reconstruct open sets over time using ts as open and window_end as close
    events = []
    trades = []
    for ts, status, side, asset, hz, pnl, we, slug in rows:
        t0 = ts_unix(ts, tz_name)
        t1 = ts_unix(we, tz_name) if we else None
        if t0 is None:
            continue
        rec = {"t0": t0, "t1": t1, "side": (side or "").lower(), "asset": (asset or "").lower(),
               "horizon": hz, "pnl": pnl, "slug": slug}
        trades.append(rec)
        events.append((t0, 1, rec))
        if t1 is not None:
            events.append((t1, -1, rec))
    events.sort(key=lambda x: (x[0], x[1]))  # closes before opens at same ts: -1 first
    open_pos = []
    clusters = []  # snapshots when 2+ same-direction
    def keyset(op):
        return {(id(r), r["side"], r["asset"]) for r in op}
    for t, typ, rec in events:
        if typ == 1:
            open_pos.append(rec)
        else:
            open_pos = [r for r in open_pos if not (r["slug"] == rec["slug"] and r["side"] == rec["side"] and r["t0"] == rec["t0"])]
        ups = [r for r in open_pos if r["side"] == "up"]
        dns = [r for r in open_pos if r["side"] == "down"]
        for label, group in (("up", ups), ("down", dns)):
            assets = {r["asset"] for r in group if r["asset"] in ASSETS}
            if len(assets) >= 2:
                clusters.append({
                    "ts": t, "dir": label, "n": len(group), "assets": sorted(assets),
                    "pnl_sum": sum(r["pnl"] or 0 for r in group if r["pnl"] is not None),
                })
    # unique overlapping episodes (collapse consecutive same dir/assets)
    episodes, last = [], None
    for c in clusters:
        sig = (c["dir"], tuple(c["assets"]))
        if last == sig:
            continue
        episodes.append(c)
        last = sig
    # P&L of trades that were part of a multi-asset same-dir cluster vs solo
    clustered_slugs = set()
    for c in episodes:
        pass
    # simpler: mark a trade clustered if during its life we observed a cluster including its direction
    n_same2 = sum(1 for e in episodes if e["n"] >= 2)
    n_same3 = sum(1 for e in episodes if len(e["assets"]) >= 3)
    n_same4 = sum(1 for e in episodes if len(e["assets"]) >= 4)
    return {
        "settled_trades": len([t for t in trades if t["pnl"] is not None]),
        "episodes_same_dir_2plus_assets": n_same2,
        "episodes_3plus": n_same3,
        "episodes_4": n_same4,
        "sample_episodes": episodes[:15],
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="data")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    cfg = load_config(a.config)
    data_dir = Path(a.data)
    paths = eval_csv_paths(data_dir) if a.all else (
        [data_dir / "evaluations.csv"] if (data_dir / "evaluations.csv").exists() else []
    )
    rows = load_eval_rows(paths)
    outcome, settle = outcomes_from_rows(rows, cfg.timezone)
    print(f"{len(rows)} eval rows, {len(outcome)} settled markets")

    series, returns = series_from_evals(rows, cfg.timezone)
    grid_start = None
    if series:
        # reconstruct start: we don't return grid times; compute from first overlapping
        # series values align to range(t0,t1,5) but we didn't keep t0. Fine for lag corr.
        print("return bars per asset:", {a: len(returns.get(a) or []) for a in ASSETS})

    lags = lag_corr(returns, "btc")
    print("\nBTC-lead lagged correlation of 5s log-returns (follower[t] vs BTC[t-lag])")
    print(f"{'pair':10} {'lag':>6} {'IS r':>8} {'IS n':>7} {'OOS r':>8} {'OOS n':>7} {'OOS sig':>8}")
    sig_oos = []
    for fol, rows_l in lags.items():
        for rec in rows_l:
            iso = rec["in_sample"] or {}
            oos = rec["out_of_sample"] or {}
            print(f"btc→{fol:3}  {rec['lag_sec']:5d}s  "
                  f"{iso.get('r', float('nan')):+8.3f} {iso.get('n', 0):7d}  "
                  f"{oos.get('r', float('nan')):+8.3f} {oos.get('n', 0):7d}  "
                  f"{'YES' if oos.get('sig95') else 'no':>8}")
            if oos.get("sig95") and (oos.get("r") or 0) > 0:
                sig_oos.append((fol, rec["lag_sec"], oos.get("r"), oos.get("n")))

    sw = same_window_outcomes(rows, outcome, settle, cfg.timezone)
    print("\nSame-window outcome correlation (realized Up=1 / Down=0)")
    print("  windows:", sw["n_windows"])
    for k, rec in sw["pairwise"].items():
        r = rec.get("r")
        print(f"  {k:10} n={rec.get('n'):5d}  r={r:+.3f}  sig={rec.get('sig95')}" if r is not None else f"  {k} n={rec.get('n')}")
    print("  all-assets same direction:")
    for hz, rec in sw["all_agree"].items():
        print(f"    {hz:4} n={rec['n']}  all-same={rec['all_same']} ({rec['pct']:.1%})")

    # Need grid_start for h1 vs 5m — recompute
    raw_t0 = []
    tmp = {a: {} for a in ASSETS}
    for r in rows:
        a = (r.get("asset") or "").lower()
        if a not in tmp:
            continue
        spot, t = f(r.get("spot")), ts_unix(r.get("ts"), cfg.timezone)
        if spot and t:
            tmp[a][int(t)] = spot
    if all(tmp[a] for a in ASSETS):
        t0 = max(min(tmp[a]) for a in ASSETS)
        grid_start = t0
    h1 = h1_vs_5m(rows, outcome, settle, returns, grid_start, cfg.timezone)
    print("\n1h signed return vs next 5m outcome (agree = 5m follows 1h direction)")
    for a, rec in h1.items():
        def fmt(s):
            if not s:
                return "—"
            c = (s.get("corr") or {}).get("r")
            sig = (s.get("corr") or {}).get("sig95")
            return f"n={s['n']} agree={s['agree_pct']:.1%} r={c:+.3f} sig={sig}"
        print(f"  {a:4}  all {fmt(rec['all'])}  | IS {fmt(rec['in_sample'])}  | OOS {fmt(rec['out_of_sample'])}")

    conc = concentration_from_ledger(data_dir, cfg.timezone)
    print("\nLive ledger concentration (same-direction overlapping positions)")
    print(" ", {k: v for k, v in conc.items() if k != "sample_episodes"})

    # Recommend
    print("\nRecommendations:")
    if sig_oos:
        print("  BTC lead significant OOS (positive) at:", sig_oos)
        print("  → candidate feature: btc_lead_mom at those lags, signed to the trade side.")
    else:
        print("  No positive, 95%-significant OOS BTC-lead lag in 5s–2m. Do not add btc_lead_mom.")
    # same-window
    strong = [k for k, rec in sw["pairwise"].items() if rec.get("sig95") and abs(rec.get("r") or 0) >= 0.25]
    if strong:
        print("  Significant same-window direction corr (|r|>=0.25):", strong)
        print("  → consider a max same-direction exposure cap; replay it before activating.")
    else:
        print("  Same-window direction correlations are weak or not significant enough to cap yet.")
    oos_h1 = []
    for a, rec in h1.items():
        s = rec.get("out_of_sample") or {}
        c = (s.get("corr") or {}) if isinstance(s.get("corr"), dict) else {}
        if s and s.get("agree_pct", 0) > 0.55 and c.get("sig95"):
            oos_h1.append((a, s["agree_pct"], c.get("r")))
    if oos_h1:
        print("  1h trend informs 5m OOS:", oos_h1)
        print("  → candidate feature: h1_trend_signed.")
    else:
        print("  1h trend does not reliably predict 5m OOS. Do not add h1_trend_signed yet.")

    doc = {"lags": lags, "same_window": sw, "h1_vs_5m": h1, "concentration": conc,
           "sig_oos_btc_lead": sig_oos, "h1_oos": oos_h1, "strong_same_window": strong}
    if a.out:
        Path(a.out).write_text(json.dumps(doc, indent=2, default=str))
        print("wrote", a.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

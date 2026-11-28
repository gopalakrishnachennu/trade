#!/usr/bin/env python3
"""Edge report: is there a repeatable, fee-aware edge in the recorded data?

Paper research only. Reads what the bot already writes and answers four
questions, each split by day so a pattern has to hold out of sample:

  1. Market calibration: buying at the ask and holding, by price bucket.
  2. Who predicts better: market mid, model, or a blend of the two (Brier).
  3. favorite_band rule: first time a side trades 92-97c (spread <= 3c).
  4. Blend rule: 50/50 model+market probability beats ask+fee (vs raw model).

Outcome labels (most to least trusted):
  * data/outcomes.csv (+ archive/*/outcomes.csv) from outcomes.OutcomeRecorder
  * "SETTLED <slug> ... settle=X strike=Y" lines in runtime logs
  * --proxy: spot vs strike at the last evaluation. OFF by default: it is
    wrong on ~3% of markets and those are the close finishes, which biases
    favourite strategies upward if you drop or mislabel them.

Usage:
    python3 scripts/edge_report.py --data data            # live data dir
    python3 scripts/edge_report.py --data ~/PolymarketData/extracted --out report.md

Every number is per contract ($1 payout), after the taker fee
theta * p * (1 - p). Standard errors are by market, so they are optimistic
when coins move together; treat ~2 SE as the minimum before trusting a rule.
"""

from __future__ import annotations

import argparse
import csv
import math
import re
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

HORIZON_S = {"5m": 300, "15m": 900, "1h": 3600}
SETTLED_RE = re.compile(r"SETTLED (\S+) (?:up|down) settle=([0-9.]+) strike=([0-9.]+)")


def f(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def find(root: Path, name: str) -> list[Path]:
    return sorted(p for p in root.rglob(name) if p.is_file())


def load_outcomes(root: Path, use_logs: bool = True) -> tuple[dict[str, int], dict[str, str]]:
    """slug -> 1 if settled up else 0, and slug -> source."""
    out, src = {}, {}
    if use_logs:
        for p in find(root, "*.log"):
            try:
                with p.open(errors="replace") as fh:
                    for line in fh:
                        if "SETTLED" not in line:
                            continue
                        m = SETTLED_RE.search(line)
                        if m:
                            slug, settle, strike = m.group(1), float(m.group(2)), float(m.group(3))
                            out[slug] = int(settle >= strike)
                            src[slug] = "log"
            except OSError:
                continue
    for p in find(root, "outcomes.csv"):
        with p.open(newline="") as fh:
            for r in csv.DictReader(fh):
                if r.get("result") in ("up", "down") and r.get("market_slug"):
                    out[r["market_slug"]] = int(r["result"] == "up")
                    src[r["market_slug"]] = "official"
    return out, src


def load_evals(root: Path) -> list[dict]:
    rows, seen = [], set()
    for p in find(root, "evaluations.csv"):
        with p.open(newline="") as fh:
            for r in csv.DictReader(fh):
                key = (r.get("market_slug"), r.get("ts"), r.get("side"))
                if key in seen:
                    continue
                seen.add(key)
                rows.append(r)
    rows.sort(key=lambda r: r.get("ts") or "")
    return rows


def proxy_outcomes(rows: list[dict]) -> dict[str, int]:
    last = {}
    for r in rows:
        last[r.get("market_slug")] = r
    out = {}
    for slug, r in last.items():
        sr, spot, ptb = f(r.get("seconds_remaining")), f(r.get("spot")), f(r.get("price_to_beat"))
        if sr is not None and sr <= 30 and spot and ptb:
            out[slug] = int(spot >= ptb)
    return out


class Bucket:
    __slots__ = ("pnl", "win", "ask", "model", "mkts", "days")

    def __init__(self):
        self.pnl, self.win, self.ask, self.model = [], [], [], []
        self.mkts, self.days = set(), defaultdict(list)

    def add(self, r):
        self.pnl.append(r["pnl"]); self.win.append(r["win"]); self.ask.append(r["ask"])
        self.model.append(r["model"]); self.mkts.add(r["slug"]); self.days[r["day"]].append(r["pnl"])

    def line(self, label: str) -> str:
        n = len(self.pnl)
        if not n:
            return f"| {label} | 0 | | | | | | |"
        mean = sum(self.pnl) / n
        var = sum((x - mean) ** 2 for x in self.pnl) / max(n - 1, 1)
        se = math.sqrt(var / max(len(self.mkts), 1))
        days = " / ".join(f"{d[5:]}: {100*sum(v)/len(v):+.1f}¢ (n={len(v)})" for d, v in sorted(self.days.items()))
        be = sum(a for a in self.ask) / n
        return (f"| {label} | {n} | {be:.3f} | {sum(self.win)/n:.3f} | {sum(self.model)/n:.3f} | "
                f"{100*mean:+.2f}¢ | ±{100*se:.2f}¢ | {days} |")


HDR = ("| bucket | n | avg ask | win rate | model p | EV/contract | SE | by day |\n"
       "|---|---|---|---|---|---|---|---|")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--data", default="data", help="data dir (searched recursively)")
    ap.add_argument("--theta", type=float, default=0.095, help="taker fee coefficient")
    ap.add_argument("--proxy", action="store_true", help="also label markets by last spot vs strike (biased)")
    ap.add_argument("--max-spread", type=float, default=0.06)
    ap.add_argument("--out", help="write markdown here as well as stdout")
    a = ap.parse_args(argv)
    root = Path(a.data).expanduser()

    evals = load_evals(root)
    outc, src = load_outcomes(root)
    if a.proxy:
        for slug, v in proxy_outcomes(evals).items():
            if slug not in outc:
                outc[slug] = v
                src[slug] = "proxy"
    all_mkts = {r.get("market_slug") for r in evals}
    lines = [f"# Edge report — {datetime.now().strftime('%Y-%m-%d %H:%M')}", "",
             f"Data: `{root}` · {len(evals):,} evaluation rows · {len(all_mkts):,} markets · "
             f"labelled {sum(1 for m in all_mkts if m in outc):,} "
             f"(official {sum(1 for m in all_mkts if src.get(m)=='official'):,}, "
             f"log {sum(1 for m in all_mkts if src.get(m)=='log'):,}, "
             f"proxy {sum(1 for m in all_mkts if src.get(m)=='proxy'):,}) · fee θ={a.theta}", ""]
    if not evals or not outc:
        lines.append("Not enough data: need evaluations.csv and outcomes (outcomes.csv or SETTLED log lines).")
        print("\n".join(lines))
        return 1

    # Build labelled rows.
    lab = []
    for r in evals:
        slug, side = r.get("market_slug"), r.get("side")
        if slug not in outc or side not in ("up", "down"):
            continue
        ask, model, spread = f(r.get("ask")), f(r.get("model_prob")), f(r.get("spread"))
        sr, liq = f(r.get("seconds_remaining")), f(r.get("liquidity_contracts")) or 0
        if ask is None or not (0.01 < ask < 0.99) or model is None or spread is None or sr is None:
            continue
        up = outc[slug]
        win = up if side == "up" else 1 - up
        fee = a.theta * ask * (1 - ask)
        hs = HORIZON_S.get(r.get("horizon"), 0)
        lab.append({"slug": slug, "side": side, "ask": ask, "model": model, "spread": spread,
                    "mid": max(0.0, ask - spread / 2), "fee": fee, "win": win, "pnl": win - ask - fee,
                    "sr": sr, "liq": liq, "frac": (sr / hs) if hs else 1.0, "day": (r.get("ts") or "")[:10],
                    "horizon": r.get("horizon"), "asset": r.get("asset")})
    tradable = [r for r in lab if r["spread"] <= a.max_spread and r["liq"] >= 50 and r["sr"] > 15]

    # One row per market/side/time-decile so a long window does not dominate.
    seen, sampled = set(), []
    for r in tradable:
        k = (r["slug"], r["side"], min(9, int(r["frac"] * 10)))
        if k not in seen:
            seen.add(k)
            sampled.append(r)

    # 1. Calibration by ask.
    edges = [0, .05, .1, .2, .3, .4, .5, .6, .7, .8, .9, .95, 1.0]
    bk = {i: Bucket() for i in range(len(edges) - 1)}
    for r in sampled:
        for i in range(len(edges) - 1):
            if edges[i] < r["ask"] <= edges[i + 1]:
                bk[i].add(r)
                break
    lines += ["## 1. Market calibration — buy at ask, hold to settlement", "",
              "Win rate above the average ask (+ fee) means that price band is underpriced.", "", HDR]
    lines += [bk[i].line(f"{edges[i]:.2f}–{edges[i+1]:.2f}") for i in bk]

    # 2. Brier.
    def brier(get):
        xs = [(get(r) - r["win"]) ** 2 for r in sampled]
        return sum(xs) / len(xs)
    lines += ["", "## 2. Who predicts better? (Brier score, lower is better)", "",
              "| source | Brier |", "|---|---|",
              f"| market mid | {brier(lambda r: r['mid']):.4f} |",
              f"| model | {brier(lambda r: r['model']):.4f} |"]
    for w in (0.3, 0.5, 0.7):
        lines.append(f"| blend {int(w*100)}% model | {brier(lambda r, w=w: w*r['model']+(1-w)*r['mid']):.4f} |")

    # 3. favorite_band: first trigger per market.
    def first_per_market(cond):
        got, out = set(), []
        for r in tradable:
            if r["slug"] in got or not cond(r):
                continue
            got.add(r["slug"])
            out.append(r)
        return out
    lines += ["", "## 3. favorite_band — first time a side trades in the band (spread ≤ 3¢), one per market", "",
              "Break-even win rate ≈ avg ask + fee.", "", HDR]
    for lo, hi in ((0.85, 0.92), (0.90, 0.95), (0.92, 0.97), (0.95, 0.99)):
        b = Bucket()
        for r in first_per_market(lambda r, lo=lo, hi=hi: lo <= r["ask"] <= hi and r["spread"] <= 0.03):
            b.add(r)
        lines.append(b.line(f"{lo:.2f}–{hi:.2f}"))

    # 4. Blend vs raw model.
    lines += ["", "## 4. Blend — 50% model + 50% mid beats ask + fee, first trigger per market/side", "", HDR]
    for th in (0.0, 0.02, 0.04, 0.08):
        b, got = Bucket(), set()
        for r in tradable:
            k = (r["slug"], r["side"])
            q = 0.5 * r["model"] + 0.5 * r["mid"]
            if k in got or q - r["ask"] - r["fee"] < th:
                continue
            got.add(k)
            b.add(r)
        lines.append(b.line(f"blend edge ≥ {th:.2f}"))
    lines += ["", "### Same rule using the raw model (what `baseline` does)", "", HDR]
    for th in (0.02, 0.04, 0.08):
        b, got = Bucket(), set()
        for r in tradable:
            k = (r["slug"], r["side"])
            if k in got or r["model"] - r["ask"] - r["fee"] < th:
                continue
            got.add(k)
            b.add(r)
        lines.append(b.line(f"model edge ≥ {th:.2f}"))

    lines += ["", "## How to read this", "",
              "- A rule is worth promoting only if EV/contract is positive on **every** day and ≥ 2 SE overall.",
              "- Paper fills assume you always get the ask; 1–2¢ of real slippage erases most small edges.",
              "- SE is by market; BTC/ETH/SOL/XRP often move together, so true uncertainty is larger."]
    text = "\n".join(lines) + "\n"
    print(text)
    if a.out:
        Path(a.out).expanduser().write_text(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())

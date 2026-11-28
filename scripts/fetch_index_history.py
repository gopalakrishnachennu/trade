#!/usr/bin/env python3
"""Download the official settlement index (CF Benchmarks via Polymarket US) at 1-second
resolution, for research and backtests. Paper research only.

    PYTHONPATH=src .venv/bin/python scripts/fetch_index_history.py --days 120 \
        --assets btc,eth,sol,xrp --out data/research/index_1s

Writes one gzip CSV per asset per UTC day: <out>/<asset>/<YYYY-MM-DD>.csv.gz with rows
`ts,close` (unix seconds, price). Resumable: days already on disk are skipped. Walks
backwards from yesterday and stops after 3 consecutive empty days (start of history).
Rate-limited (default 2 requests/s) so it can run next to the live bot.
"""

from __future__ import annotations

import argparse
import gzip
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from polymarket_bot.client import PublicClient  # noqa: E402
from polymarket_bot.config import load_config  # noqa: E402
from polymarket_bot.feeds import parse_series  # noqa: E402


def fetch_day(client, assets, day_start: int, sleep_s: float) -> dict[str, dict[int, float]]:
    out = {a: {} for a in assets}
    for h in range(24):
        start = day_start + h * 3600
        for attempt in range(4):
            try:
                data = client.asset_price_history([f"crypto:{a}" for a in assets], start, start + 3600,
                                                  "ASSET_PRICE_BUCKET_1S")
                break
            except Exception as exc:  # noqa: BLE001
                if attempt == 3:
                    print(f"  hour {h} failed: {exc}", flush=True)
                    data = {}
                time.sleep(2 + 3 * attempt)
        for sym, pts in parse_series(data).items():
            if sym in out:
                for p in pts:
                    if start <= p.ts < start + 3600:
                        out[sym][p.ts] = p.close
        time.sleep(sleep_s)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--days", type=int, default=120)
    ap.add_argument("--assets", default="btc,eth,sol,xrp")
    ap.add_argument("--out", default="data/research/index_1s")
    ap.add_argument("--sleep", type=float, default=0.5)
    a = ap.parse_args(argv)
    cfg = load_config(a.config)
    client = PublicClient(cfg.public_base, cfg.user_agent, 20.0, 2.0)
    assets = [x.strip().lower() for x in a.assets.split(",") if x.strip()]
    out = Path(a.out)
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    empty_run = 0
    for d in range(1, a.days + 1):
        day = today - timedelta(days=d)
        name = day.strftime("%Y-%m-%d")
        if all((out / s / f"{name}.csv.gz").exists() for s in assets):
            continue
        t0 = time.time()
        got = fetch_day(client, assets, int(day.timestamp()), a.sleep)
        n = {s: len(v) for s, v in got.items()}
        if sum(n.values()) == 0:
            empty_run += 1
            print(f"{name}: empty ({empty_run})", flush=True)
            if empty_run >= 3:
                print("reached start of history", flush=True)
                break
            continue
        empty_run = 0
        for s, series in got.items():
            if not series:
                continue
            (out / s).mkdir(parents=True, exist_ok=True)
            tmp = out / s / f".{name}.tmp"
            with gzip.open(tmp, "wt") as fh:
                fh.write("ts,close\n")
                for ts in sorted(series):
                    fh.write(f"{ts},{series[ts]!r}\n")
            tmp.replace(out / s / f"{name}.csv.gz")
        print(f"{name}: {n} in {time.time() - t0:.0f}s", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

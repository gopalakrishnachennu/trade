#!/usr/bin/env python3
"""Download Polymarket US Up/Down market price history (Up ask / Down ask paths) for
backtests. Paper research only.

    PYTHONPATH=src .venv/bin/python scripts/fetch_market_history.py --days 60 \
        --out data/research/market_1m

Uses GET /v1/price-history?symbol=<slug>&timestamp.startTimestamp=..&timestamp.endTimestamp=..
&fidelity=1, which returns book-derived display prices: `longPrice` (Up, from best ask)
and `shortPrice` (Down, 1 - best bid on Up). The last point after the window end is the
resolution (1/0).

Writes one gzip CSV per UTC day: <out>/<YYYY-MM-DD>.csv.gz with rows
`slug,asset,horizon,window_start,ts,up,down`. Resumable (finished days are skipped);
walks back from yesterday; stops after 3 consecutive days with no data at all.
"""

from __future__ import annotations

import argparse
import gzip
import threading
from concurrent.futures import ThreadPoolExecutor
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from polymarket_bot.client import PublicClient  # noqa: E402
from polymarket_bot.config import load_config  # noqa: E402

HMIN = {"5m": 5, "15m": 15, "1h": 60}


def slug_for(asset: str, horizon: str, start: datetime) -> str:
    prefix = "cpc" if asset == "btc" else f"cpc{asset}"
    return f"{prefix}-{asset}-updown-{horizon}-{start.strftime('%Y-%m-%d-%H%M')}z"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--days", type=int, default=60)
    ap.add_argument("--assets", default="btc,eth,sol,xrp")
    ap.add_argument("--horizons", default="15m,1h,5m")
    ap.add_argument("--out", default="data/research/market_1m")
    ap.add_argument("--rps", type=float, default=6.0, help="total requests/s across workers")
    ap.add_argument("--workers", type=int, default=4)
    a = ap.parse_args(argv)
    cfg = load_config(a.config)
    local = threading.local()

    def client():
        if not hasattr(local, "c"):
            local.c = PublicClient(cfg.public_base, cfg.user_agent, 20.0, a.rps / a.workers)
        return local.c

    def fetch(job):
        slug, asset, h, s0, step = job
        params = {"symbol": slug, "timestamp.startTimestamp": s0 - 60,
                  "timestamp.endTimestamp": s0 + step * 60 + 120, "fidelity": 1}
        for attempt in range(3):
            try:
                hist = (client().get("/v1/price-history", params, attempts=1) or {}).get("history") or []
                break
            except Exception:  # noqa: BLE001
                time.sleep(1 + 2 * attempt)
        else:
            return []
        out = []
        for p in hist:
            try:
                out.append(f"{slug},{asset},{h},{s0},{int(p['timestamp'])},"
                           f"{float(p.get('longPrice', 'nan'))},{float(p.get('shortPrice', 'nan'))}")
            except (KeyError, TypeError, ValueError):
                continue
        return out

    pool = ThreadPoolExecutor(max_workers=a.workers)
    assets = [x.strip() for x in a.assets.split(",") if x.strip()]
    horizons = [x.strip() for x in a.horizons.split(",") if x.strip()]
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    empty = 0
    for d in range(1, a.days + 1):
        day = today - timedelta(days=d)
        name = day.strftime("%Y-%m-%d")
        dest = out / f"{name}.csv.gz"
        if dest.exists():
            continue
        t0, rows, markets = time.time(), [], 0
        jobs = []
        for h in horizons:
            step = HMIN[h]
            for k in range(0, 24 * 60, step):
                start = day + timedelta(minutes=k)
                for asset in assets:
                    jobs.append((slug_for(asset, h, start), asset, h, int(start.timestamp()), step))
        for res in pool.map(fetch, jobs):
            if res:
                markets += 1
                rows.extend(res)
        if not rows:
            empty += 1
            print(f"{name}: empty ({empty})", flush=True)
            if empty >= 3:
                print("reached start of history", flush=True)
                break
            continue
        empty = 0
        tmp = out / f".{name}.tmp"
        with gzip.open(tmp, "wt") as fh:
            fh.write("slug,asset,horizon,window_start,ts,up,down\n")
            fh.write("\n".join(rows) + "\n")
        tmp.replace(dest)
        print(f"{name}: {markets} markets, {len(rows)} points in {time.time() - t0:.0f}s", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Download Binance spot 1-second klines (public archive data.binance.vision) as a
proxy for the real-time price that the 60 s-average settlement index lags.
Paper research only.

    .venv/bin/python scripts/fetch_binance_1s.py --days 70 --out data/research/binance_1s

Writes <out>/<asset>/<YYYY-MM-DD>.csv.gz with `ts,close` (unix seconds). Resumable.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import io
import sys
import time
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

SYMBOLS = {"btc": "BTCUSDT", "eth": "ETHUSDT", "sol": "SOLUSDT", "xrp": "XRPUSDT"}
URL = "https://data.binance.vision/data/spot/daily/klines/{s}/1s/{s}-1s-{d}.zip"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=70)
    ap.add_argument("--assets", default="btc,eth,sol,xrp")
    ap.add_argument("--out", default="data/research/binance_1s")
    a = ap.parse_args(argv)
    out = Path(a.out)
    today = datetime.now(timezone.utc).date()
    for d in range(1, a.days + 1):
        day = (today - timedelta(days=d)).isoformat()
        for asset in [x.strip() for x in a.assets.split(",") if x.strip()]:
            dest = out / asset / f"{day}.csv.gz"
            if dest.exists():
                continue
            url = URL.format(s=SYMBOLS[asset], d=day)
            try:
                with urllib.request.urlopen(url, timeout=60) as r:
                    blob = r.read()
            except Exception as exc:  # noqa: BLE001
                print(f"{day} {asset}: {exc}", flush=True)
                continue
            zf = zipfile.ZipFile(io.BytesIO(blob))
            rows = []
            with zf.open(zf.namelist()[0]) as fh:
                for rec in csv.reader(io.TextIOWrapper(fh)):
                    try:
                        t = int(rec[0])
                    except ValueError:
                        continue  # header
                    t = t // 1_000_000 if t > 10**14 else t // 1000  # us or ms
                    rows.append(f"{t},{rec[4]}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(".tmp")
            with gzip.open(tmp, "wt") as g:
                g.write("ts,close\n" + "\n".join(rows) + "\n")
            tmp.replace(dest)
            print(f"{day} {asset}: {len(rows)}", flush=True)
            time.sleep(0.2)
    return 0


if __name__ == "__main__":
    sys.exit(main())

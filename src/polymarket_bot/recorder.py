"""Live data recorder (paper research). Non-critical: never trips HALT.

Everything the bot sees live is saved in compact daily files so later models can
be trained on exactly what was observable at each moment. Some of it cannot be
downloaded again later (live Coinbase spot at 1 s, order-book depth, the model's
own inputs at decision time), so it must be recorded as it happens.

    data/research/live/YYYY-MM-DD/      (UTC day; gzip, append-safe)
      index_1s.csv.gz    ts,asset,close              official 60 s-average index, 1 s
      spot_1s.csv.gz     ts,asset,price              Coinbase mid, 1 s
      books.csv.gz       ts,slug,up_bid,up_ask,down_bid,down_ask,bid_sz,ask_sz,
                         last,bids5,offers5          every new book snapshot, top 5 levels
      signals.csv.gz     ts,slug,asset,horizon,side,secs_left,strike,index,spot,
                         model_p,p_raw,source,ask,edge,spread,liq,vol,passed,
                         strategy,reason             each market/side, at most every 5 s
      markets.csv.gz     slug,asset,horizon,window_start,window_end,strike,first_seen
                         one row per market (written again once the strike appears)

A daily job (after 00:20 UTC) backfills the official index and 1-minute market
prices for the previous day (scripts/fetch_*_history.py, resumable) and pushes
data/research to the research-data branch with /root/push_research.sh if present.

It reads only the runtime bus snapshots the trading workers already publish, so
it adds no API load except the once-a-day backfill.
"""

from __future__ import annotations

import gzip
import io
import logging
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger(__name__)

COLS = {
    "index_1s": ["ts", "asset", "close"],
    "spot_1s": ["ts", "asset", "price"],
    "books": ["ts", "slug", "up_bid", "up_ask", "down_bid", "down_ask", "bid_sz", "ask_sz",
              "last", "bids5", "offers5"],
    "signals": ["ts", "slug", "asset", "horizon", "side", "secs_left", "strike", "index", "spot",
                "model_p", "p_raw", "source", "ask", "edge", "spread", "liq", "vol", "passed",
                "strategy", "reason"],
    "markets": ["slug", "asset", "horizon", "window_start", "window_end", "strike", "first_seen"],
}
SIGNAL_EVERY_S = 5.0
FLUSH_EVERY_S = 10.0
MIN_FREE_BYTES = 2 * 1024 ** 3   # stop writing below 2 GB free


def _fmt(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, float):
        if v != v:
            return ""
        return repr(round(v, 8))
    s = str(v)
    if any(c in s for c in ',"\n'):
        s = '"' + s.replace('"', "'").replace("\n", " ") + '"'
    return s


def _levels(levels, n: int = 5) -> str:
    out = []
    for lv in (levels or [])[:n]:
        try:
            out.append(f"{float(lv['price']):g}:{float(lv['qty']):g}")
        except Exception:
            continue
    return "|".join(out)


class DailyWriter:
    """Buffers rows per stream and appends them as gzip members to today's file."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.buf: dict[str, list[str]] = {k: [] for k in COLS}

    def add(self, stream: str, row: list) -> None:
        self.buf[stream].append(",".join(_fmt(v) for v in row))

    def pending(self) -> int:
        return sum(len(v) for v in self.buf.values())

    def flush(self, now: Optional[float] = None) -> int:
        day = datetime.fromtimestamp(now or time.time(), timezone.utc).strftime("%Y-%m-%d")
        d = self.root / day
        n = 0
        try:
            if shutil.disk_usage(self.root.parent if self.root.parent.exists() else "/").free < MIN_FREE_BYTES:
                log.warning("recorder: low disk, dropping %d rows", self.pending())
                self.buf = {k: [] for k in COLS}
                return 0
        except Exception:
            pass
        d.mkdir(parents=True, exist_ok=True)
        for stream, rows in self.buf.items():
            if not rows:
                continue
            path = d / f"{stream}.csv.gz"
            new = not path.exists()
            text = ("\n".join(([",".join(COLS[stream])] if new else []) + rows) + "\n").encode()
            with open(path, "ab") as f:
                with gzip.GzipFile(fileobj=f, mode="wb", compresslevel=6) as gz:
                    gz.write(text)
            n += len(rows)
            self.buf[stream] = []
        return n


class Recorder:
    def __init__(self, root: Path):
        self.w = DailyWriter(root)
        self.last_index: dict[str, int] = {}
        self.last_spot: dict[str, int] = {}
        self.last_book: dict[str, float] = {}
        self.last_signal: dict[tuple, float] = {}
        self.markets_seen: dict[str, bool] = {}   # slug -> strike recorded

    def on_indexes(self, payload: dict) -> None:
        for asset, rows in (payload.get("history") or {}).items():
            last = self.last_index.get(asset, 0)
            for p in rows or []:
                ts = int(p.get("ts") or 0)
                if ts > last:
                    self.w.add("index_1s", [ts, asset, p.get("close")])
                    last = ts
            self.last_index[asset] = last
        for asset, rows in (payload.get("spot") or {}).items():
            last = self.last_spot.get(asset, 0)
            for p in rows or []:
                ts = int(p.get("ts") or 0)
                if ts > last:
                    self.w.add("spot_1s", [ts, asset, p.get("close")])
                    last = ts
            self.last_spot[asset] = last

    def on_books(self, payload: dict) -> None:
        for slug, b in (payload.get("books") or {}).items():
            ts = b.get("polled_ts")
            if ts is None or ts <= self.last_book.get(slug, 0):
                continue
            self.last_book[slug] = ts
            self.w.add("books", [round(float(ts), 3), slug, b.get("up_bid"), b.get("up_ask"),
                                 b.get("down_bid"), b.get("down_ask"), b.get("bid_shares"),
                                 b.get("ask_shares"), b.get("last_trade"),
                                 _levels(b.get("bids")), _levels(b.get("offers"))])
        if len(self.last_book) > 2000:
            self.last_book.clear()

    def on_signals(self, payload: dict, now: float) -> None:
        for s in payload.get("signals") or []:
            key = (s.get("market_slug"), s.get("side"))
            if now - self.last_signal.get(key, 0) < SIGNAL_EVERY_S:
                continue
            self.last_signal[key] = now
            reasons = s.get("reasons") or []
            self.w.add("signals", [round(now, 3), s.get("market_slug"), s.get("asset"), s.get("horizon"),
                                   s.get("side"), s.get("seconds_remaining"), s.get("price_to_beat"),
                                   s.get("spot"), s.get("spot_live"), s.get("model_prob"),
                                   s.get("model_p_raw"), s.get("model_source"), s.get("ask"),
                                   s.get("edge_after_fees"), s.get("spread"),
                                   s.get("liquidity_contracts"), s.get("annualized_vol"),
                                   bool(s.get("passed")), s.get("strategy"),
                                   reasons[0] if reasons else ""])
        if len(self.last_signal) > 4000:
            self.last_signal.clear()

    def on_markets(self, payload: dict, now: float) -> None:
        for m in payload.get("markets") or []:
            slug = m.get("slug")
            if not slug:
                continue
            strike = m.get("price_to_beat")
            have = self.markets_seen.get(slug)
            if have is None or (have is False and strike is not None):
                self.markets_seen[slug] = strike is not None
                self.w.add("markets", [slug, m.get("asset"), m.get("horizon"), m.get("window_start"),
                                       m.get("window_end"), strike, round(now, 3)])
        if len(self.markets_seen) > 5000:
            self.markets_seen.clear()


def recompress_day(day_dir: Path) -> None:
    """Rewrite each finished day's many small gzip members as one (about 2x smaller)."""
    for path in Path(day_dir).glob("*.csv.gz"):
        try:
            data = gzip.open(path, "rb").read()
            tmp = path.with_suffix(".tmp")
            with gzip.open(tmp, "wb", compresslevel=9) as f:
                f.write(data)
            os.replace(tmp, path)
        except Exception as e:
            log.warning("recorder recompress %s failed: %s", path, e)


def daily_backfill(repo: Path, python: str = sys.executable, live_root: Optional[Path] = None) -> None:
    """Recompress yesterday's live files, backfill official index + market prices
    (resumable scripts), then push."""
    if live_root is not None:
        from datetime import timedelta
        y = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
        if (Path(live_root) / y).exists():
            recompress_day(Path(live_root) / y)
    cmds = [
        [python, "scripts/fetch_index_history.py", "--days", "3"],
        [python, "scripts/fetch_market_history.py", "--days", "3", "--horizons", "15m,1h",
         "--out", "data/research/market_1m"],
        [python, "scripts/fetch_market_history.py", "--days", "3", "--horizons", "5m",
         "--out", "data/research/market_5m"],
    ]
    for c in cmds:
        if not (repo / c[1]).exists():
            continue
        try:
            subprocess.run(["nice", "-n", "10"] + c, cwd=repo, timeout=3600,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:
            log.warning("recorder backfill %s failed: %s", c[1], e)
    push = Path("/root/push_research.sh")
    if push.exists() and os.access(push, os.X_OK):
        try:
            subprocess.run([str(push)], timeout=1800, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:
            log.warning("recorder push failed: %s", e)


def run_recorder(cfg, bus, stop: dict, beat=None) -> int:
    data_dir = Path(cfg.sqlite_path).parent
    repo = Path(__file__).resolve().parents[2]
    rec = Recorder(data_dir / "research" / "live")
    seqs: dict[str, Any] = {}
    last_flush = time.monotonic()
    last_backfill_day = None
    while not stop.get("stop"):
        now = time.time()
        for name in ("indexes", "books", "engine", "discovery"):
            try:
                snap = bus.snapshot(name)
            except Exception:
                snap = None
            if not snap or snap.get("seq") == seqs.get(name):
                continue
            seqs[name] = snap.get("seq")
            payload = snap.get("payload") or {}
            try:
                if name == "indexes":
                    rec.on_indexes(payload)
                elif name == "books":
                    rec.on_books(payload)
                elif name == "engine":
                    rec.on_signals(payload, now)
                else:
                    rec.on_markets(payload, now)
            except Exception as e:
                log.warning("recorder %s: %s", name, e)
        if time.monotonic() - last_flush >= FLUSH_EVERY_S:
            try:
                n = rec.w.flush(now)
                if beat:
                    beat(status="ok", rows=n)
            except Exception as e:
                log.warning("recorder flush failed: %s", e)
            last_flush = time.monotonic()
        utc = datetime.now(timezone.utc)
        day = utc.strftime("%Y-%m-%d")
        if utc.hour == 0 and utc.minute >= 20 and last_backfill_day != day:
            last_backfill_day = day
            # In a thread: the backfill can take minutes, and the live streams
            # only keep ~7-12 minutes of history in the bus snapshots.
            import threading
            threading.Thread(target=daily_backfill, args=(repo, sys.executable, rec.w.root), daemon=True,
                             name="recorder-backfill").start()
        time.sleep(1.0)
    try:
        rec.w.flush()
    except Exception:
        pass
    return 0

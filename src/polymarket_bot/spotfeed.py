"""Live exchange price feed (Coinbase Exchange public REST, no key). Paper only.

The settlement index is a 60 s rolling average of spot, so the live price leads it by
~30 s. This feed is NON-critical: errors only mark it stale and the model falls back
to the index-only fair value. It never trips HALT.
"""
from __future__ import annotations

import json
import logging
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from .models import PricePoint

log = logging.getLogger(__name__)
BASE = "https://api.exchange.coinbase.com"
PRODUCTS = {"btc": "BTC-USD", "eth": "ETH-USD", "sol": "SOL-USD", "xrp": "XRP-USD"}


def _get(path: str, timeout: float = 3.0):
    req = urllib.request.Request(BASE + path, headers={"User-Agent": "polymarket-paper-bot/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


class SpotFeed:
    def __init__(self, assets: list[str], keep_seconds: int = 3700):
        self.assets = [a for a in assets if a in PRODUCTS]
        self.keep = keep_seconds
        self.series: dict[str, dict[int, float]] = {a: {} for a in self.assets}
        self.last_ok: dict[str, float] = {}
        self.pool = ThreadPoolExecutor(max_workers=max(1, len(self.assets)))
        self.seeded = False

    def seed(self) -> None:
        """Backfill one hour of 1-minute closes so volatility is available at once."""
        for a in self.assets:
            try:
                rows = _get(f"/products/{PRODUCTS[a]}/candles?granularity=60")
                for r in rows[:70]:  # [time, low, high, open, close, volume], newest first
                    t = int(r[0]) + 59
                    self.series[a][t] = float(r[4])
            except Exception as exc:  # noqa: BLE001
                log.warning("spot seed failed for %s: %s", a, exc)
        self.seeded = True

    def _tick(self, a: str) -> Optional[tuple[int, float]]:
        d = _get(f"/products/{PRODUCTS[a]}/ticker", timeout=2.0)
        bid, ask = float(d.get("bid") or 0), float(d.get("ask") or 0)
        px = (bid + ask) / 2 if bid > 0 and ask > 0 else float(d["price"])
        return int(time.time()), px

    def poll(self) -> None:
        if not self.seeded:
            self.seed()
        futs = {a: self.pool.submit(self._tick, a) for a in self.assets}
        now = time.time()
        for a, f in futs.items():
            try:
                t, px = f.result(timeout=3.0)
                s = self.series[a]
                last = max(s) if s else None
                s[t] = px
                if last is not None and t - last > 1:   # fill 1-2 s gaps with the last value
                    for u in range(last + 1, t):
                        s.setdefault(u, s[last])
                self.last_ok[a] = now
                if len(s) > self.keep + 300:
                    cut = t - self.keep
                    for u in [u for u in s if u < cut]:
                        del s[u]
            except Exception as exc:  # noqa: BLE001
                log.debug("spot tick failed for %s: %s", a, exc)

    def age(self, a: str) -> Optional[float]:
        t = self.last_ok.get(a)
        return None if t is None else time.time() - t

    def points(self, a: str, step_old: int = 10, recent: int = 720) -> list[dict]:
        """Compact history: last `recent` s at 1 s, older every `step_old` s."""
        s = self.series.get(a) or {}
        if not s:
            return []
        t_last = max(s)
        return [{"ts": t, "close": s[t]} for t in sorted(s) if t >= t_last - recent or t % step_old == 0]


def to_points(rows) -> list[PricePoint]:
    return [PricePoint(ts=int(r["ts"]), close=float(r["close"]), tick_count=1) for r in rows or []]

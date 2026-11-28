"""Settlement outcome recorder for EVERY discovered market (paper research data).

Before this, outcomes were only known for markets some book traded, which made
honest backtests impossible (342 of 1,416 markets labelled on Nov 24-25). This
module remembers every market it sees and, once its window has ended and the
60 settlement prints are in, appends one row to data/outcomes.csv:

    ts (recorded, America/New_York), market_slug, asset, horizon, window_end,
    price_to_beat, settlement_price, result (up/down)

`ts` comes first so the archiver can date and move pre-today rows.

It runs inside the non-critical strategy_lab process. It never trades, never
touches the ledger, and a failure here never trips HALT (INVARIANTS 5).
"""

from __future__ import annotations

import csv
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from .executor import round_settlement, settlement_average

log = logging.getLogger(__name__)

FIELDS = ["ts", "market_slug", "asset", "horizon", "window_end", "price_to_beat",
          "settlement_price", "result"]
GIVE_UP_SECONDS = 900  # stop waiting for prints this long after window end


class OutcomeRecorder:
    def __init__(self, path: Path, tz_name: str = "America/New_York"):
        self.path = Path(path)
        self.tz = ZoneInfo(tz_name)
        self.pending: dict[str, object] = {}   # slug -> Market
        self.done: set[str] = set()
        if self.path.exists():
            try:
                with self.path.open(newline="") as f:
                    for r in csv.DictReader(f):
                        if r.get("market_slug"):
                            self.done.add(r["market_slug"])
            except Exception as exc:  # corrupt file: keep going, append only
                log.warning("outcomes: could not read %s: %s", self.path, exc)

    def observe(self, markets) -> None:
        for m in markets:
            slug = getattr(m, "slug", None)
            if not slug or slug in self.done:
                continue
            prev = self.pending.get(slug)
            # Keep the version with a stamped strike.
            if prev is None or getattr(m, "price_to_beat", None) is not None:
                self.pending[slug] = m

    def record_due(self, prices: dict, now: Optional[float] = None) -> list[dict]:
        now_ts = int(time.time() if now is None else now)
        rows: list[dict] = []
        for slug, m in list(self.pending.items()):
            end_ts = int(m.window_end.timestamp())
            if now_ts < end_ts + 1:
                continue
            if now_ts > end_ts + GIVE_UP_SECONDS:
                self.pending.pop(slug, None)
                continue
            strike = getattr(m, "price_to_beat", None)
            if strike is None:
                continue
            avg = settlement_average(prices.get(m.asset) or [], end_ts)
            if avg is None:
                continue
            settle = round_settlement(avg, getattr(m, "price_decimals", 2) or 2)
            rows.append({
                "ts": datetime.now(timezone.utc).astimezone(self.tz).isoformat(),
                "market_slug": slug, "asset": m.asset, "horizon": m.horizon,
                "window_end": m.window_end.isoformat(), "price_to_beat": strike,
                "settlement_price": settle, "result": "up" if settle >= strike else "down",
            })
            self.pending.pop(slug, None)
            self.done.add(slug)
        if rows:
            self._append(rows)
        return rows

    def _append(self, rows: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        new = not self.path.exists() or self.path.stat().st_size == 0
        with self.path.open("a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            if new:
                w.writeheader()
            w.writerows(rows)

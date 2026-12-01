"""Market-making experiment (paper, shadow only; never touches the main book).

Instead of paying the ask (taker), it rests a limit BUY order (bid) below the
model's fair value and waits for a seller. Makers pay no fee on Polymarket.

Quote (Avellaneda-Stoikov idea, one lot per market side so inventory skew is 0):
    fair  p   = the engine's model probability for that side (spot model + market blend)
    bid       = min(p - HALF_SPREAD, best_bid + 1c, best_ask - 1c), rounded down to 1c
    post only if MIN_PX <= bid <= MAX_PX and p - bid >= MIN_MARGIN
    size      = floor(min(MAX_LOSS_USD, 5% of cash) / bid) contracts (max loss = cost)

Fill rule (conservative): the bid is filled only when a LATER order-book snapshot
(polled at least 2 s after the quote was placed or last moved) shows that side's
best ask at or below our bid, i.e. sellers came down to our price. A quote
that changes price loses its place and restarts the 2 s clock.

Hold to expiry; settle with the official rule S = A(T1 - 1) >= K (see
executor.settlement_value). One fill per market side; never both sides of one
market; at most MAX_SAME_DIR open positions in the same direction per window
end (coins move together).

Research on recorded data (Nov 30 - Dec 1) found this LOSES 4-14c per contract
because fills happen when the price is moving against us (adverse selection).
It runs here so live evidence can confirm or overturn that.
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger(__name__)

NAME = "market_maker"
HALF_SPREAD = 0.03
MIN_MARGIN = 0.04
MIN_PX, MAX_PX = 0.05, 0.85
MAX_LOSS_USD = 12.0
MAX_FRAC_CASH = 0.05
MIN_REST_S = 2.0
NO_QUOTE_FINAL_S = 20
MAX_SAME_DIR = 2
HORIZONS = ("5m", "15m", "1h")
DESCRIPTION = ("Experiment: rests limit bids below the model's fair value (maker, no fee) and holds to expiry. "
               "Fills only when a later book shows sellers at our price. Shadow only.")


def _f(x) -> Optional[float]:
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


class MakerBook:
    def __init__(self, root: Path, starting_cash: float = 1000.0):
        self.dir = Path(root) / NAME
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "orders.jsonl"
        self.starting_cash = float(starting_cash)
        self.orders: dict[str, dict] = {}
        self.quotes: dict[tuple, dict] = {}
        self.done: set[tuple] = set()          # (slug, side) already filled
        self._load()

    # ---------- persistence ----------
    def _load(self) -> None:
        if not self.path.exists():
            return
        for line in self.path.read_text().splitlines():
            try:
                o = json.loads(line)
            except Exception:
                continue
            self.orders[o["id"]] = o
        for o in self.orders.values():
            self.done.add((o["market_slug"], o["side"]))

    def _write(self, o: dict) -> None:
        self.orders[o["id"]] = o
        with self.path.open("a") as f:
            f.write(json.dumps(o, default=str) + "\n")

    @property
    def cash(self) -> float:
        c = self.starting_cash
        for o in self.orders.values():
            c -= float(o["cost_usd"])
            if o["status"] == "settled":
                c += float(o.get("payout_usd") or 0.0)
        return c

    def open_orders(self) -> list[dict]:
        return [o for o in self.orders.values() if o["status"] == "open"]

    # ---------- one loop step ----------
    def step(self, now: float, markets: dict, books: dict, signals: list, price_map: dict,
             settle_fn) -> list[str]:
        events: list[str] = []
        events += self._settle(now, markets, price_map, settle_fn)
        events += self._fills(now, books)
        self._quote(now, markets, books, signals)
        return events

    def _settle(self, now, markets, price_map, settle_fn) -> list[str]:
        out = []
        for o in self.open_orders():
            end = _f(o.get("window_end_ts"))
            if end is None or now < end + 5:
                continue
            s = settle_fn(price_map.get(o["asset"]) or [], int(end))
            k = _f(o.get("price_to_beat"))
            if s is None or k is None:
                continue
            up = s >= k
            win = up if o["side"] == "up" else (not up)
            payout = float(o["contracts"]) if win else 0.0
            o = {**o, "status": "settled", "result": "win" if win else "loss", "settlement_price": s,
                 "payout_usd": round(payout, 4), "pnl_usd": round(payout - float(o["cost_usd"]), 4),
                 "settled_ts": now}
            self._write(o)
            out.append(f"[{NAME}] SETTLED {o['side'].upper()} {o['asset'].upper()} {o['horizon']} "
                       f"{o['result']} pnl ${o['pnl_usd']:+.2f}")
        return out

    def _fills(self, now, books) -> list[str]:
        out = []
        for key, q in list(self.quotes.items()):
            slug, side = key
            b = books.get(slug) or {}
            ts = _f(b.get("polled_ts"))
            ask = _f(b.get(f"{side}_ask"))
            if ts is None or ask is None or ts < q["posted_ts"] + MIN_REST_S:
                continue
            if ask <= q["px"] + 1e-9:
                n = q["contracts"]
                o = {"id": f"mm-{slug}-{side}", "ts": now, "market_slug": slug, "asset": q["asset"],
                     "horizon": q["horizon"], "side": side, "contracts": n, "price": q["px"],
                     "fee_usd": 0.0, "cost_usd": round(n * q["px"], 4), "model_prob": q["p"],
                     "edge_after_fees": round(q["p"] - q["px"], 4), "price_to_beat": q["strike"],
                     "window_end": q["window_end"], "window_end_ts": q["window_end_ts"],
                     "status": "open", "result": None, "pnl_usd": None}
                self._write(o)
                self.done.add(key)
                del self.quotes[key]
                out.append(f"[{NAME}] FILL {side.upper()} {q['asset'].upper()} {q['horizon']} "
                           f"@ {q['px']:.2f} x{n:g} (fair {q['p']:.2f})")
        return out

    def _quote(self, now, markets, books, signals) -> None:
        open_ = self.open_orders()
        held = {(o["market_slug"]) for o in open_}
        dir_count: dict[tuple, int] = {}
        for o in open_:
            dk = (o["side"], o.get("window_end_ts"))
            dir_count[dk] = dir_count.get(dk, 0) + 1
        cash = self.cash
        wanted: dict[tuple, dict] = {}
        for s in signals:
            slug, side = s.get("market_slug"), s.get("side")
            m = markets.get(slug)
            if not m or s.get("horizon") not in HORIZONS or side not in ("up", "down"):
                continue
            key = (slug, side)
            if key in self.done or slug in held:
                continue
            p = _f(s.get("model_prob"))
            secs = _f(s.get("seconds_remaining"))
            strike = _f(s.get("price_to_beat"))
            b = books.get(slug) or {}
            bid0, ask0 = _f(b.get(f"{side}_bid")), _f(b.get(f"{side}_ask"))
            if p is None or secs is None or secs < NO_QUOTE_FINAL_S or strike is None or ask0 is None:
                continue
            end_ts = m.window_end.timestamp() if getattr(m, "window_end", None) else None
            if dir_count.get((side, end_ts), 0) >= MAX_SAME_DIR:
                continue
            px = p - HALF_SPREAD
            if bid0 is not None:
                px = min(px, bid0 + 0.01)
            px = min(px, ask0 - 0.01)
            px = math.floor(px * 100 + 1e-9) / 100
            if not (MIN_PX <= px <= MAX_PX) or p - px < MIN_MARGIN:
                continue
            n = math.floor(min(MAX_LOSS_USD, max(0.0, cash) * MAX_FRAC_CASH) / px)
            if n < 1:
                continue
            wanted[key] = {"px": px, "contracts": n, "p": round(p, 4), "asset": s.get("asset"),
                           "horizon": s.get("horizon"), "strike": strike,
                           "window_end": m.window_end.isoformat() if end_ts else None,
                           "window_end_ts": end_ts}
        new: dict[tuple, dict] = {}
        for key, w in wanted.items():
            old = self.quotes.get(key)
            if old and abs(old["px"] - w["px"]) < 1e-9:
                new[key] = {**old, "p": w["p"]}          # keep queue time
            else:
                new[key] = {**w, "posted_ts": now}
        # one side per market: keep the side with the larger margin
        by_slug: dict[str, tuple] = {}
        for key, q in new.items():
            cur = by_slug.get(key[0])
            if cur is None or (q["p"] - q["px"]) > (new[cur]["p"] - new[cur]["px"]):
                by_slug[key[0]] = key
        self.quotes = {k: new[k] for k in by_slug.values()}

    # ---------- reporting ----------
    def metrics_entry(self, tz_name: str) -> dict[str, Any]:
        from .strategy_lab import compute_metrics, recent_trades
        orders = list(self.orders.values())
        met = compute_metrics(orders, self.starting_cash, tz_name)
        return {"description": DESCRIPTION, "experiment": True,
                "params": {"half_spread": HALF_SPREAD, "min_margin": MIN_MARGIN, "max_px": MAX_PX,
                           "max_loss_usd": MAX_LOSS_USD},
                "metrics": met, "today": {"pnl": None, "phase": f"{len(self.quotes)} live quotes",
                                          "cash": round(self.cash, 2)},
                "recent": recent_trades(orders, 40)}

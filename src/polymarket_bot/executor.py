from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from .config import Config
from .models import Market, PaperOrder, PricePoint, Signal
from .risk import RiskManager, RiskState
from .sizing import size_order
from .store import Store

log = logging.getLogger(__name__)


def _ts(tz: str, when: Optional[datetime] = None) -> str:
    now = when or datetime.now(timezone.utc)
    return now.astimezone(ZoneInfo(tz)).isoformat()


def settlement_average(points: list[PricePoint], window_end_ts: int) -> Optional[float]:
    """Simple average of 1s closes in [T-60, T). Official rule on docs.polymarket.us."""
    by_ts = {p.ts: p.close for p in points}
    vals = [by_ts[t] for t in range(window_end_ts - 60, window_end_ts) if t in by_ts]
    if len(vals) < 30:
        return None
    return sum(vals) / len(vals)


def settlement_value(points: list[PricePoint], window_end_ts: int) -> Optional[float]:
    """Official statistic at the close: the API's 1 s series is already the 60 s
    average, so the settlement is its value at T-1 (verified: strikes equal the
    value at T0-1 for 1,416/1,416 markets; outcomes checked against resolutions)."""
    for p in reversed(points):
        if p.ts == window_end_ts - 1:
            return float(p.close)
        if p.ts < window_end_ts - 1:
            break
    return None


def round_settlement(avg: float, decimals: int) -> float:
    return round(avg, decimals)


class PaperExecutor:
    """Simulated taker fills. Never sends orders to Polymarket US."""

    def __init__(self, cfg: Config, store: Store, risk: RiskManager, state: RiskState):
        self.cfg = cfg
        self.store = store
        self.risk = risk
        self.state = state
        self.cash = cfg.starting_cash
        # Optional Callable(asset, start, end) -> list[PricePoint]. Used only when a
        # window's settlement prints are no longer in the live buffer.
        self.history_fetcher = None
        self._history_tried: dict[tuple, float] = {}

    def try_fill(self, signal: Signal, market: Market, pattern_mult: float = 1.0, stake_usd: float = 0.0) -> Optional[PaperOrder]:
        tz = self.cfg.timezone
        now = datetime.now(timezone.utc)
        lock = self.risk.lock_state(self.state)
        contracts, cost, fee = size_order(
            signal, market, self.cash, self.cfg,
            self.risk.size_multiplier(self.state), pattern_mult=pattern_mult, stake_usd=stake_usd,
            session_pnl=getattr(lock, "pnl", None),
        )
        if contracts <= 0:
            log.info(
                "skip size=0 %s %s %s edge=%.4f ask=%.3f cash=%.2f",
                market.slug, signal.side, market.horizon, signal.edge_after_fees, signal.ask, self.cash,
            )
            return None
        reason = self.risk.allow(self.state, market.slug, cost, self.cash, asset=market.asset, side=signal.side)
        order = PaperOrder(
            id=str(uuid.uuid4()),
            ts=_ts(tz, now),
            market_slug=market.slug,
            asset=market.asset,
            horizon=market.horizon,
            side=signal.side,
            contracts=contracts,
            price=signal.ask,
            fee_usd=fee,
            cost_usd=cost,
            model_prob=signal.model_prob,
            edge_after_fees=signal.edge_after_fees,
            price_to_beat=market.price_to_beat,
            window_end=market.window_end.isoformat(),
        )
        if reason:
            # Do not persist recurring risk blocks (already in the market / at
            # the concurrent cap) — they fire every poll and drown the trade log.
            recurring = reason.startswith("already have an open position") or reason.startswith("max ")
            if recurring:
                log.debug("paper skip %s: %s", market.slug, reason)
                return None
            order.status = "rejected"
            order.reject_reason = reason
            self.store.write_order(order)
            log.info("paper reject %s: %s", market.slug, reason)
            return order
        self.cash -= cost
        order.status = "open"
        self.risk.register_open(self.state, order)
        self.store.write_order(order)
        log.info(
            "PAPER FILL %s %s %.2f ct @ %.3f fee=$%.2f cost=$%.2f edge=%.4f p=%.3f cash=$%.2f",
            market.slug, signal.side, contracts, signal.ask, fee, cost,
            signal.edge_after_fees, signal.model_prob, self.cash,
        )
        return order

    def settle_due(self, markets_by_slug: dict[str, Market], prices: dict[str, list[PricePoint]]) -> list[PaperOrder]:
        settled: list[PaperOrder] = []
        now_ts = int(datetime.now(timezone.utc).timestamp())
        for order in list(self.state.open_orders.values()):
            market = markets_by_slug.get(order.market_slug)
            end_ts = int(datetime.fromisoformat(order.window_end.replace("Z", "+00:00")).timestamp()) if order.window_end else None
            if end_ts is None and market is not None:
                end_ts = int(market.window_end.timestamp())
            if end_ts is None or now_ts < end_ts + 1:
                continue
            asset = order.asset or (market.asset if market else "")
            pts = prices.get(asset, [])
            avg = settlement_value(pts, end_ts)
            if avg is None and self.history_fetcher is not None and now_ts >= end_ts + 30:
                key = (asset, end_ts)
                if now_ts - self._history_tried.get(key, 0) >= 60:
                    self._history_tried[key] = now_ts
                    try:
                        hist = self.history_fetcher(asset, end_ts - 120, end_ts + 5)
                        avg = settlement_value(hist, end_ts)
                        if avg is not None:
                            log.info("settlement prints for %s fetched from history API", order.market_slug)
                    except Exception as exc:  # network: try again next minute
                        log.warning("history fetch failed for %s: %s", order.market_slug, exc)
            if avg is None:
                log.info("waiting for settlement prints %s (end=%s)", order.market_slug, end_ts)
                continue
            decimals = market.price_decimals if market else 2
            settle_px = round_settlement(avg, decimals)
            strike = order.price_to_beat
            if strike is None and market is not None:
                strike = market.price_to_beat
            if strike is None:
                log.warning("cannot settle %s: no price_to_beat", order.market_slug)
                continue
            went_up = settle_px >= strike
            won = (order.side == "up" and went_up) or (order.side == "down" and not went_up)
            payout = order.contracts * (1.0 if won else 0.0)
            pnl = payout - order.cost_usd
            order.status = "settled"
            order.settlement_price = settle_px
            order.result = "win" if won else "loss"
            order.payout_usd = payout
            order.pnl_usd = pnl
            self.cash += payout
            self.risk.register_settle(self.state, order)
            self.store.update_order(order)
            settled.append(order)
            log.info(
                "SETTLED %s %s settle=%.4f strike=%.4f %s pnl=$%.2f cash=$%.2f",
                order.market_slug, order.side, settle_px, strike, order.result, pnl, self.cash,
            )
        return settled

    def close_for_exit(self, order, fill, reason: str, now_iso: str):
        """Sell some or all of an open paper position at the bid, charging the exit fee once.

        Full exit mutates `order` to settled. A partial fill writes a child settled
        order and shrinks this one in place. Returns the settled (child or self) order.
        """
        import uuid
        from .models import PaperOrder

        qty = float(fill.contracts)
        if qty <= 1e-12 or fill.vwap is None:
            return None
        cost_ct = (order.cost_usd / order.contracts) if order.contracts else 0.0
        fee_ct = (order.fee_usd / order.contracts) if order.contracts else 0.0
        exit_cost = cost_ct * qty
        payout = float(fill.proceeds_usd)
        pnl = payout - exit_cost
        leftover = float(order.contracts) - qty
        note = (f"exited at bid {fill.vwap:.3f} ({reason}) at {now_iso}")

        if leftover <= 1e-9:
            order.status = "settled"
            order.settlement_price = fill.vwap
            order.result = "win" if pnl > 0 else "loss"
            order.payout_usd = payout
            order.pnl_usd = pnl
            order.reject_reason = note
            self.cash += payout
            self.risk.register_settle(self.state, order)
            self.store.update_order(order)
            return order

        child = PaperOrder(
            id=str(uuid.uuid4()), ts=order.ts, market_slug=order.market_slug,
            asset=order.asset, horizon=order.horizon, side=order.side,
            contracts=qty, price=order.price, fee_usd=fee_ct * qty + float(fill.fee_usd),
            cost_usd=exit_cost, model_prob=order.model_prob, edge_after_fees=order.edge_after_fees,
            price_to_beat=order.price_to_beat, window_end=order.window_end,
            status="settled", settlement_price=fill.vwap,
            result="win" if pnl > 0 else "loss", payout_usd=payout, pnl_usd=pnl,
            reject_reason=f"partial {note}",
        )
        order.contracts = leftover
        order.cost_usd = cost_ct * leftover
        order.fee_usd = fee_ct * leftover
        self.cash += payout
        self.store.update_order(order)
        self.store.write_order(child)
        # Parent stays open (same id). Credit only the child's realized P&L.
        self.state.realized_pnl = float(self.state.realized_pnl or 0.0) + pnl
        from .risk import settle_time
        st = settle_time(child, self.cfg.timezone)
        if self.state.all_settles is not None:
            self.state.all_settles.append((st, pnl))
        else:
            self.state.settles = list(self.state.settles or []) + [(st, pnl)]
        return child

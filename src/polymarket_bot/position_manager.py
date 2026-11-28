"""Active position management: re-score open paper positions every tick.

Sell if the net bid (minus exit fee and slippage, given visible depth) is
greater than the EV of holding (model P × $1, shrunk for uncertainty),
subject to hysteresis, a minimum hold, and a hard ban on stale data.

Policies are composable (EV, take-profit, trailing, model-P collapse,
near-expiry vol guard). The live switch is exits.mode: off | shadow | active.
HALT behaviour: auto-exits do not fire (hold to settlement); operator flatten
still works. No bid or a stale book/index → hold. Re-entry after an exit in
the same window needs a cooldown and a fresh edge, and never flips side.
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence
from zoneinfo import ZoneInfo

from .fees import fee_per_contract, taker_fee_usd
from .models import Book, BookLevel, PaperOrder, parse_iso

ET = ZoneInfo("America/New_York")


def _f(x) -> Optional[float]:
    if x is None or x == "":
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    if v != v or v in (float("inf"), float("-inf")):
        return None
    return v


def shrink_prob(p: float, shrink: float) -> float:
    """Pull a probability toward 0.5. shrink=0 leaves p unchanged; 1 → 0.5."""
    s = max(0.0, min(1.0, float(shrink)))
    p = max(0.0, min(1.0, float(p)))
    return p * (1.0 - s) + 0.5 * s


def payoff_ratio(ask: float, fee_pc: float) -> float:
    """Net win / net loss for a $1 payout contract, including the entry fee."""
    cost = float(ask) + float(fee_pc)
    win = 1.0 - cost
    if cost <= 0 or win <= 0:
        return 0.0
    return win / cost


def rank_key(edge: float, ask: float, fee_pc: float, edge_tie: float = 0.01) -> tuple:
    """Prefer higher edge; at nearly-equal EV prefer the better win/loss ratio."""
    pr = payoff_ratio(ask, fee_pc)
    # Bucket edge so close EVs lose to payoff ratio.
    bucket = -round(float(edge) / max(edge_tie, 1e-6))
    return (bucket, -pr, -float(edge))


def loss_budget(cash: float, session_pnl: Optional[float], *,
                max_per_bet: float, frac_bankroll: float,
                frac_session: float, min_cap: float) -> float:
    """Max dollars we are willing to lose on one new trade (the full stake)."""
    cap = float(max_per_bet)
    if frac_bankroll > 0 and cash > 0:
        cap = min(cap, float(cash) * float(frac_bankroll))
    if (session_pnl is not None and frac_session > 0
            and float(session_pnl) >= max(float(min_cap), 1.0)):
        cap = min(cap, float(session_pnl) * float(frac_session))
    return max(float(min_cap), cap)


def exit_levels(book: Optional[Book], side: str) -> list[tuple[float, float]]:
    """Bid levels to sell `side`, best first. Down uses the complementary offer."""
    if book is None:
        return []
    if side == "up":
        lvls = [(l.price, l.qty) for l in (book.bids or []) if l.price > 0 and l.qty > 0]
        lvls.sort(key=lambda x: -x[0])
        if not lvls:
            bid = book.mark_price("up")
            sz = float(book.bid_shares or 0.0)
            if bid is not None and bid > 0:
                lvls = [(float(bid), sz if sz > 0 else 0.0)]
        return lvls
    # Selling Down ≈ buying Up at the offer (complementary bid ≈ 1 - up_ask).
    offers = [(l.price, l.qty) for l in (book.offers or []) if l.price > 0 and l.qty > 0]
    offers.sort(key=lambda x: x[0])
    out: list[tuple[float, float]] = []
    for px, qty in offers:
        bid = max(0.01, min(0.99, round(1.0 - px, 4)))
        out.append((bid, qty))
    if not out:
        bid = book.mark_price("down")
        sz = float(book.ask_shares or 0.0)
        if bid is not None and bid > 0:
            out = [(float(bid), sz if sz > 0 else 0.0)]
    return out


@dataclass
class ExitFill:
    contracts: float
    vwap: Optional[float]
    fee_usd: float
    proceeds_usd: float
    leftover: float
    assumed_full_depth: bool = False


def walk_bids(levels: Sequence[tuple[float, float]], contracts: float, theta: float,
              *, assume_full_if_empty_size: bool = True) -> ExitFill:
    """Walk visible bid depth; fee each level with the official taker formula."""
    remaining = float(contracts)
    notionals = 0.0
    fee = 0.0
    filled = 0.0
    assumed = False
    prepared: list[tuple[float, float]] = []
    for px, sz in levels:
        if px is None or px <= 0 or px >= 1:
            continue
        q = float(sz or 0.0)
        if q <= 0 and assume_full_if_empty_size and not prepared:
            q = remaining
            assumed = True
        if q <= 0:
            continue
        prepared.append((float(px), q))
    for px, q in prepared:
        if remaining <= 1e-12:
            break
        take = min(remaining, q)
        fee += taker_fee_usd(theta, take, px)
        notionals += take * px
        filled += take
        remaining -= take
    if filled <= 0:
        return ExitFill(0.0, None, 0.0, 0.0, float(contracts), assumed)
    vwap = notionals / filled
    return ExitFill(filled, vwap, fee, notionals - fee, max(0.0, remaining), assumed)


@dataclass
class ExitParams:
    mode: str = "off"                 # off | shadow | active
    policy: str = "combined"          # ev | take_profit | trailing | p_collapse | expiry | combined
    min_hold_seconds: float = 30.0
    hysteresis_usd: float = 0.02      # per contract; sell only if sell_ev - hold_ev > this
    stale_book_seconds: float = 15.0
    stale_index_seconds: float = 15.0
    shrink: float = 0.25
    tp_net: float = 0.08              # take-profit: net proceeds/ct − entry cost/ct
    trail_giveback: float = 0.05      # drop from peak bid (per contract, pre-fee)
    p_collapse: float = 0.15          # exit if model p fell this much from entry
    p_floor: float = 0.48
    expiry_guard_seconds: float = 75.0
    expiry_near_sigma: float = 0.6    # |spot-strike| / (spot*sigma_remaining)
    expiry_vol_mult: float = 1.4      # realized short-horizon vol vs entry/window vol
    expiry_hysteresis_usd: float = 0.0
    reentry_cooldown_seconds: float = 45.0
    reentry_min_edge: float = 0.04
    halt_exits: str = "hold"          # hold (fail-closed). flatten is operator-only.
    theta: float = 0.095
    # Entry caps (payoff-aware sizing). 0 disables a cap (except max_per_bet).
    max_loss_frac_bankroll: float = 0.02
    max_loss_frac_session_gain: float = 0.40
    min_loss_cap_usd: float = 8.0


def params_from_cfg(cfg) -> ExitParams:
    raw = {}
    try:
        raw = dict((getattr(cfg, "raw", None) or {}).get("exits") or {})
    except Exception:
        raw = {}

    def pick(*keys, default=None):
        for k in keys:
            if hasattr(cfg, k):
                try:
                    v = getattr(cfg, k)
                    v = v() if callable(v) else v
                    if v is not None:
                        return v
                except Exception:
                    pass
            if k in raw and raw[k] is not None:
                return raw[k]
        return default

    mode = str(pick("exit_mode", "mode", default="off") or "off").lower()
    if mode not in ("off", "shadow", "active"):
        mode = "off"
    policy = str(pick("exit_policy", "policy", default="combined") or "combined").lower()
    return ExitParams(
        mode=mode,
        policy=policy,
        min_hold_seconds=float(pick("min_hold_seconds", default=30.0) or 30.0),
        hysteresis_usd=float(pick("hysteresis_usd", default=0.02) or 0.0),
        stale_book_seconds=float(pick("stale_book_seconds", default=15.0) or 15.0),
        stale_index_seconds=float(pick("stale_index_seconds", default=15.0) or 15.0),
        shrink=float(pick("shrink", "exit_shrink", default=0.25) or 0.0),
        tp_net=float(pick("tp_net", default=0.08) or 0.0),
        trail_giveback=float(pick("trail_giveback", default=0.05) or 0.0),
        p_collapse=float(pick("p_collapse", default=0.15) or 0.0),
        p_floor=float(pick("p_floor", default=0.48) or 0.0),
        expiry_guard_seconds=float(pick("expiry_guard_seconds", default=75.0) or 0.0),
        expiry_near_sigma=float(pick("expiry_near_sigma", default=0.6) or 0.6),
        expiry_vol_mult=float(pick("expiry_vol_mult", default=1.4) or 1.4),
        expiry_hysteresis_usd=float(pick("expiry_hysteresis_usd", default=0.0) or 0.0),
        reentry_cooldown_seconds=float(pick("reentry_cooldown_seconds", default=45.0) or 45.0),
        reentry_min_edge=float(pick("reentry_min_edge", default=0.04) or 0.0),
        halt_exits=str(pick("halt_exits", default="hold") or "hold"),
        theta=float(getattr(cfg, "fee_theta", 0.095) or 0.095),
        max_loss_frac_bankroll=float(pick("max_loss_frac_bankroll", default=0.02) or 0.0),
        max_loss_frac_session_gain=float(pick("max_loss_frac_session_gain", default=0.40) or 0.0),
        min_loss_cap_usd=float(pick("min_loss_cap_usd", default=8.0) or 0.0),
    )



@dataclass
class ExitDecision:
    action: str                       # hold | exit | partial
    reason: str
    rule: Optional[str] = None        # ev | take_profit | trailing | p_collapse | expiry_guard | no_bid | stale | min_hold | halt
    sell_ev: Optional[float] = None   # expected proceeds per contract, net of exit fee
    hold_ev: Optional[float] = None   # shrunk model P (expected $1 payout)
    model_p: Optional[float] = None
    model_p_adj: Optional[float] = None
    bid: Optional[float] = None
    fill: Optional[ExitFill] = None
    hysteresis: float = 0.0
    peak_bid: Optional[float] = None
    seconds_left: Optional[float] = None
    stale: bool = False
    shadow: bool = False

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        if self.fill is not None:
            d["fill"] = asdict(self.fill)
        return d


def _hold(reason: str, **kw) -> ExitDecision:
    return ExitDecision(action="hold", reason=reason, **kw)


def evaluate_exit(
    *,
    contracts: float,
    entry_price: float,
    entry_cost_usd: float,
    entry_p: Optional[float],
    entry_ts: Optional[float],
    side: str,
    now_ts: float,
    model_p: Optional[float],
    book: Optional[Book],
    book_age: Optional[float],
    index_age: Optional[float],
    seconds_left: Optional[float],
    spot: Optional[float] = None,
    strike: Optional[float] = None,
    vol: Optional[float] = None,
    entry_vol: Optional[float] = None,
    short_vol: Optional[float] = None,
    peak_bid: Optional[float] = None,
    params: Optional[ExitParams] = None,
    halted: bool = False,
    theta: Optional[float] = None,
) -> ExitDecision:
    """Pure exit decision. Never looks at future data; caller passes only as-of now."""
    p = params or ExitParams()
    th = float(theta if theta is not None else p.theta)
    qty = float(contracts)
    if qty <= 0:
        return _hold("no position")

    if halted and str(p.halt_exits).lower() != "flatten":
        return _hold("halt: hold to settlement (auto-exits disabled; operator can flatten)",
                     rule="halt")

    if entry_ts is not None and p.min_hold_seconds > 0:
        held = now_ts - float(entry_ts)
        if held < p.min_hold_seconds:
            return _hold(f"min hold {p.min_hold_seconds:.0f}s ({held:.0f}s elapsed)",
                         rule="min_hold", seconds_left=seconds_left, model_p=model_p)

    stale = False
    stale_why = []
    if book_age is not None and book_age > p.stale_book_seconds:
        stale, stale_why = True, stale_why + [f"book {book_age:.0f}s old"]
    if index_age is not None and index_age > p.stale_index_seconds:
        stale, stale_why = True, stale_why + [f"index {index_age:.0f}s old"]
    if stale:
        return _hold("stale data: " + ", ".join(stale_why) + " — hold (never exit on stale)",
                     rule="stale", stale=True, seconds_left=seconds_left, model_p=model_p)

    levels = exit_levels(book, side)
    if not levels:
        return _hold("no bid — hold to settlement", rule="no_bid",
                     seconds_left=seconds_left, model_p=model_p)

    fill = walk_bids(levels, qty, th)
    if fill.contracts <= 0 or fill.vwap is None:
        return _hold("no bid depth — hold to settlement", rule="no_bid",
                     seconds_left=seconds_left, model_p=model_p, bid=levels[0][0])

    sell_ev = fill.proceeds_usd / fill.contracts  # per contract, net of exit fee
    bid = fill.vwap
    new_peak = bid if peak_bid is None else max(float(peak_bid), bid)

    p_adj = shrink_prob(model_p, p.shrink) if model_p is not None else None
    hold_ev = p_adj  # expected $ payout if we hold to settlement (no exit fee)
    cost_ct = float(entry_cost_usd) / qty if qty else float(entry_price)

    # Near-expiry tightening.
    hyst = float(p.hysteresis_usd)
    expiry_hot = False
    expiry_reason = ""
    if (seconds_left is not None and p.expiry_guard_seconds > 0
            and seconds_left <= p.expiry_guard_seconds):
        near = False
        if spot and strike and vol and spot > 0:
            # Remaining-time sigma in price units (annualized vol × sqrt(t/year) × spot).
            sig = float(spot) * float(vol) * math.sqrt(max(float(seconds_left), 1.0) / (365.25 * 24 * 3600))
            if sig > 0 and abs(float(spot) - float(strike)) / sig <= p.expiry_near_sigma:
                near = True
        vol_spike = (short_vol is not None and (entry_vol or vol)
                     and float(entry_vol or vol) > 0
                     and float(short_vol) >= float(entry_vol or vol) * p.expiry_vol_mult)
        if near or vol_spike:
            expiry_hot = True
            hyst = min(hyst, float(p.expiry_hysteresis_usd))
            bits = []
            if near:
                bits.append("strike near")
            if vol_spike:
                bits.append("vol spike")
            expiry_reason = "expiry guard (" + ", ".join(bits) + f", {seconds_left:.0f}s left)"

    pol = p.policy or "combined"
    want: list[str] = []

    def uses(*names: str) -> bool:
        return pol in names or pol == "combined" or pol == "all"

    if uses("ev", "combined", "all") and hold_ev is not None:
        if sell_ev - hold_ev > hyst + 1e-12:
            want.append("ev")

    if uses("take_profit", "ev_tp", "combined", "all") and p.tp_net > 0:
        if sell_ev - cost_ct >= p.tp_net - 1e-12:
            want.append("take_profit")

    if uses("trailing", "ev_trail", "combined", "all") and p.trail_giveback > 0:
        if new_peak is not None and (new_peak - bid) >= p.trail_giveback - 1e-12:
            # Only trail once we are in profit net of both fees, so a dip off a
            # red position does not force a panic sale on its own.
            if sell_ev - cost_ct > 0:
                want.append("trailing")

    if uses("p_collapse", "ev_pcollapse", "combined", "all") and model_p is not None:
        if p.p_floor > 0 and model_p <= p.p_floor + 1e-12:
            want.append("p_collapse")
        elif entry_p is not None and p.p_collapse > 0 and (entry_p - model_p) >= p.p_collapse - 1e-12:
            want.append("p_collapse")

    if uses("expiry", "expiry_guard", "combined", "all") and expiry_hot and hold_ev is not None:
        if sell_ev - hold_ev > hyst + 1e-12:
            want.append("expiry_guard")

    base_kw = dict(
        sell_ev=round(sell_ev, 6), hold_ev=None if hold_ev is None else round(hold_ev, 6),
        model_p=None if model_p is None else round(float(model_p), 6),
        model_p_adj=None if p_adj is None else round(p_adj, 6),
        bid=round(bid, 6), fill=fill, hysteresis=hyst, peak_bid=new_peak,
        seconds_left=seconds_left,
    )

    if not want:
        why = "hold: "
        if hold_ev is None:
            why += f"bid {bid:.3f} net {sell_ev:.3f}; no model P to compare"
        else:
            why += (f"bid {bid:.3f} net {sell_ev:.3f} vs hold EV {hold_ev:.3f} "
                    f"(need +{hyst:.3f} hysteresis)")
        if expiry_reason:
            why += f"; {expiry_reason} not triggered"
        return _hold(why, **base_kw)

    rule = want[0]
    leftover = fill.leftover
    action = "partial" if leftover > 1e-9 else "exit"
    p_txt = "n/a" if model_p is None else f"{model_p:.3f}"
    e_txt = "n/a" if entry_p is None else f"{entry_p:.3f}"
    h_txt = "n/a" if hold_ev is None else f"{hold_ev:.3f}"
    bits = {
        "ev": f"EV exit: net bid {sell_ev:.3f} > hold EV {h_txt} + {hyst:.3f}",
        "take_profit": f"take-profit: net {sell_ev - cost_ct:+.3f}/ct ≥ target {p.tp_net:.3f}",
        "trailing": f"trailing: bid {bid:.3f} gave back {new_peak - bid:.3f} from peak {new_peak:.3f}",
        "p_collapse": (f"model-P collapse: p={p_txt} from entry {e_txt}"
                       + (f", floor {p.p_floor:.2f}" if model_p is not None and model_p <= p.p_floor else "")),
        "expiry_guard": f"{expiry_reason}: net bid {sell_ev:.3f} vs hold EV {h_txt}",
    }
    reason = "; ".join(bits[r] for r in want if r in bits) or rule
    if fill.assumed_full_depth:
        reason += " (depth assumed full at best bid)"
    if action == "partial":
        reason += f"; partial {fill.contracts:.2f}/{qty:.2f} ct"
    return ExitDecision(action=action, reason=reason, rule=rule, **base_kw)


def entry_ts_unix(order: PaperOrder) -> Optional[float]:
    dt = parse_iso(order.ts) if order.ts else None
    if dt is None:
        return None
    return dt.timestamp()


# ---------------------------------------------------------------------------
# Re-entry journal (survives a restart; never blocks settlement).
# ---------------------------------------------------------------------------

@dataclass
class ExitRecord:
    ts: float
    slug: str
    side: str
    reason: str
    pnl_usd: float
    window_end: str = ""
    shadow: bool = False
    order_id: str = ""


class ExitJournal:
    """JSONL log of exits + in-memory re-entry gates."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.records: list[ExitRecord] = []
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            for line in self.path.read_text().splitlines()[-2000:]:
                if not line.strip():
                    continue
                d = json.loads(line)
                self.records.append(ExitRecord(
                    ts=float(d.get("ts") or 0), slug=str(d.get("slug") or ""),
                    side=str(d.get("side") or ""), reason=str(d.get("reason") or ""),
                    pnl_usd=float(d.get("pnl_usd") or 0), window_end=str(d.get("window_end") or ""),
                    shadow=bool(d.get("shadow")), order_id=str(d.get("order_id") or ""),
                ))
        except Exception:
            pass

    def append(self, rec: ExitRecord) -> None:
        self.records.append(rec)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps({
            "ts": rec.ts, "ts_et": datetime.fromtimestamp(rec.ts, ET).strftime("%Y-%m-%d %I:%M:%S %p %Z"),
            "slug": rec.slug, "side": rec.side, "reason": rec.reason, "pnl_usd": rec.pnl_usd,
            "window_end": rec.window_end, "shadow": rec.shadow, "order_id": rec.order_id,
        }, separators=(",", ":"))
        with self.path.open("a") as f:
            f.write(line + "\n")

    def recent(self, n: int = 100, include_shadow: bool = True) -> list[dict]:
        out = []
        for r in reversed(self.records):
            if r.shadow and not include_shadow:
                continue
            out.append(asdict(r))
            if len(out) >= n:
                break
        return out

    def reentry_block(self, slug: str, side: str, now_ts: float, params: ExitParams,
                      edge: Optional[float] = None) -> Optional[str]:
        """Return a reject reason, or None if a fresh entry is allowed."""
        hits = [r for r in self.records if r.slug == slug and not r.shadow]
        if not hits:
            return None
        last = max(hits, key=lambda r: r.ts)
        age = now_ts - last.ts
        if last.side != side:
            return (f"re-entry blocked: already exited {last.side.upper()} in this window "
                    f"({last.reason[:80]}); no flip-flop")
        if age < params.reentry_cooldown_seconds:
            left = params.reentry_cooldown_seconds - age
            return f"re-entry cooldown {left:.0f}s after exit ({last.reason[:60]})"
        if edge is not None and edge < params.reentry_min_edge:
            return (f"re-entry needs fresh edge ≥ {params.reentry_min_edge:.3f} "
                    f"(got {edge:.3f}) after an exit")
        return None


def reconstruct_bid(side: str, ask: Optional[float], spread: Optional[float],
                    other_ask: Optional[float] = None) -> Optional[float]:
    """Reconstruct a bid from stored evaluation quotes.

    Live spread is defined as up_ask + down_ask − 1, which equals the
    same-side bid–ask when the book is complementary. Limitations are
    documented by the replay script.
    """
    a, s, o = _f(ask), _f(spread), _f(other_ask)
    if o is not None:
        bid = 1.0 - o
        if 0.0 < bid < 1.0:
            return round(bid, 4)
    if a is not None and s is not None:
        bid = a - s
        if 0.0 < bid < 1.0:
            return round(bid, 4)
    return None

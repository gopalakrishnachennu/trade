"""Fair-value model for Polymarket US crypto Up/Down windows (paper research).

Verified facts (docs/MODEL.md):
- The Asset Prices API 1-second series is already the official settlement statistic,
  a 60-second rolling average A(t) of the real-time index. The strike equals A at the
  second before the window opens (1,416 of 1,416 markets) and the settlement is A at
  the second before it closes.
- Because A is a moving average, 1-second changes are almost perfectly autocorrelated
  (lag-1 ~0.99). Volatility must be measured on >= 60 s changes, and the recent slope
  of A predicts where it is heading (the real price is ahead of its own average).

Model (probit):
    h        = seconds from the decision to the settlement print
    sigma    = per-second vol of the real index, from 300 s changes of A over the last
               hour: sd(dA_300) * sqrt(300 / (300 - W/3)) / sqrt(300)
    V(h)     = h - 2W/3 for h >= W, h^3 / (3 W^2) below (variance multiplier of the
               remaining, unknown part of a W-second average; W = 60)
    sd       = sigma * sqrt(V(h))
    z        = ln(A_t / K) / sd,  zmK = (ln A_t - ln A_{t-K}) / sd  (K = 10, 30, 60, 300 s)
    P(Up)    = Phi(b0 + b1 z + b2 zm10 + b3 zm30 + b4 zm60 + b5 zm300)

Coefficients are fitted out of sample on months of official index history
(scripts/fit_fair_model.py) and stored in data/models/fair_v2.json; the defaults below
are the fitted values at the time of writing.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Optional, Sequence

W = 60
DEFAULT_COEFS = {
    "all": [-0.0142, 1.016, 3.1609, -0.3149, -0.0903, -0.0369],
    "5m": [0.0028, 0.9777, 3.5522, -0.5338, -0.0306, -0.0169],
    "15m": [0.0005, 0.9132, 2.8301, -0.2203, -0.0929, -0.0049],
    "1h": [-0.041, 1.1548, 1.6597, 0.5493, -0.2695, -0.1352],
}
FEATS = ("z", "zm10", "zm30", "zm60", "zm300")


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def veff(h: float) -> float:
    h = max(float(h), 0.0)
    return (h - 2 * W / 3 if h >= W else h ** 3 / (3 * W * W)) + 1.0


def _lookup(by_ts: dict, ts: int, tol: int) -> Optional[float]:
    """Close at ts, or the nearest earlier point within tol seconds."""
    for d in range(0, tol + 1):
        v = by_ts.get(ts - d)
        if v is not None:
            return v
    return None


def sigma_per_second(points: Sequence, now_ts: Optional[int] = None) -> Optional[float]:
    """Per-second vol of the real index from 300 s changes of the smoothed series over
    the last hour; falls back to 60 s changes over what is available."""
    if not points:
        return None
    by_ts = {int(p.ts): float(p.close) for p in points if float(p.close) > 0}
    last = max(by_ts) if now_ts is None else min(max(by_ts), int(now_ts) - 1)
    for step, n_max, need, tol in ((300, 12, 6, 15), (60, 15, 5, 5)):
        vals = [_lookup(by_ts, last - step * k, tol) for k in range(n_max + 1)]
        logs = [math.log(v) for v in vals if v is not None]
        diffs = [a - b for a, b in zip(logs, logs[1:])] if len(logs) == len(vals) else []
        if len(diffs) < need:
            # tolerate gaps: use the longest prefix of consecutive values
            run = []
            for v in vals:
                if v is None:
                    break
                run.append(math.log(v))
            diffs = [a - b for a, b in zip(run, run[1:])]
        if len(diffs) >= need:
            var = sum(d * d for d in diffs) / len(diffs)
            return math.sqrt(var / step) * math.sqrt(step / (step - W / 3))
    return None


def features(points: Sequence, strike: float, window_end_ts: int, now_ts: int,
             sigma_floor: float = 2e-5) -> Optional[dict]:
    if not points or strike is None or strike <= 0:
        return None
    by_ts = {int(p.ts): float(p.close) for p in points if float(p.close) > 0}
    if not by_ts:
        return None
    t_last = min(max(by_ts), int(now_ts) - 1)
    A = _lookup(by_ts, t_last, 5)
    if A is None:
        return None
    sig = sigma_per_second(points, now_ts)
    sig = max(sig if sig is not None else sigma_floor, sigma_floor)
    h = max(int(window_end_ts) - 1 - t_last, 0)
    sd = sig * math.sqrt(veff(h))
    lnA = math.log(A)
    out = {"A": A, "h": h, "sigma": sig, "sd": sd, "z": (lnA - math.log(strike)) / sd}
    for lag in (10, 30, 60, 300):
        prev = _lookup(by_ts, t_last - lag, 5 if lag >= 60 else 2)
        out[f"zm{lag}"] = 0.0 if prev is None else (lnA - math.log(prev)) / sd
    return out


class FairValueModel:
    def __init__(self, coefs: Optional[dict] = None):
        self.coefs = dict(DEFAULT_COEFS)
        if coefs:
            self.coefs.update({k: list(v) for k, v in coefs.items() if len(v) == 1 + len(FEATS)})

    @classmethod
    def load(cls, path: Path) -> "FairValueModel":
        try:
            data = json.loads(Path(path).read_text())
            return cls(data.get("coefs"))
        except Exception:
            return cls()

    def coef_for(self, horizon: Optional[str]) -> list:
        return self.coefs.get(str(horizon), self.coefs["all"])

    def prob_up(self, points: Sequence, strike: float, window_end_ts: int, now_ts: int,
                horizon: Optional[str] = None) -> Optional[float]:
        f = features(points, strike, window_end_ts, now_ts)
        if f is None:
            return None
        if f["h"] <= 0:
            return 1.0 if f["A"] >= strike else 0.0
        b = self.coef_for(horizon)
        x = b[0] + sum(bi * max(-30.0, min(30.0, f[k])) for bi, k in zip(b[1:], FEATS))
        return min(1.0 - 1e-6, max(1e-6, norm_cdf(x)))


# ---------------------------------------------------------------------------
# Spot-aware model (fair_v3): uses a live exchange price, which the 60 s-average
# settlement index lags by ~30 s. Verified on Binance vs the official index: the
# index is a 60 s rolling mean of spot (residual ~3 bp), and ln(spot/index) predicts
# the index's next-minute change (corr 0.63-0.67).

SPOT_DEFAULT_COEFS = {
    # probit on [1, zs, z]; refitted by scripts/fit_fair_model.py
    "5m": [0.0082, 1.0526, 0.094],
    "15m": [-0.0157, 0.9446, 0.0762],
    "1h": [-0.0384, 1.0865, 0.1014],
}
# Market blend: P = sigmoid(a + b*logit(mid) + c*logit(P_model)), mid = (up_ask + 1 - down_ask)/2.
# Fitted on 10 days of 1-minute market prices (+60 s aligned); intercept fixed at 0 (Up/Down symmetry).
BLEND_DEFAULT = {
    "5m": [0.0, 0.6981, 0.305],
    "15m": [0.0, 0.8192, 0.1458],
    "1h": [0.0, 0.7592, 0.407],
}
BASIS_NOISE = 1.5e-4


def _mean60_spot(spot: dict, end_excl: int) -> Optional[float]:
    vals = [spot.get(t) for t in range(end_excl - 61, end_excl - 1)]
    vals = [v for v in vals if v is not None]
    return sum(vals) / len(vals) if len(vals) >= 45 else None


def spot_features(index_points: Sequence, spot_points: Sequence, strike: float,
                  window_end_ts: int, now_ts: int) -> Optional[dict]:
    """Expected settlement from the locked part of the final 60 s average plus the live
    price for the seconds still to come, in index units (trailing basis)."""
    if not index_points or not spot_points or not strike:
        return None
    idx = {int(p.ts): float(p.close) for p in index_points}
    spot = {int(p.ts): float(p.close) for p in spot_points}
    t = int(now_ts)
    p_now = _lookup(spot, t - 1, 3)
    if p_now is None:
        return None
    # basis: median over the last ~10 min of ln(A(u) / mean60_spot(u))
    bs = []
    for u in range(t - 600, t, 30):
        a = idx.get(u)
        m = _mean60_spot(spot, u)
        if a and m:
            bs.append(math.log(a / m))
    if len(bs) < 5:
        return None
    bs.sort()
    basis = bs[len(bs) // 2]
    k = math.exp(basis)
    w_lo, w_hi = window_end_ts - 62, window_end_ts - 2      # settlement averages P over [T1-62, T1-2)
    known = [spot[u] for u in range(w_lo, min(w_hi, t - 1)) if u in spot]
    n_known = min(len(known), 60)
    es = (sum(known[:60]) * k + (60 - n_known) * p_now * k) / 60.0
    # vol of the live price from 60 s changes over the last hour
    logs = [_lookup(spot, t - 1 - 60 * j, 60) for j in range(61)]
    run = []
    for v in logs:
        if v is None:
            break
        run.append(math.log(v))
    if len(run) < 11:
        return None
    diffs = [a - b for a, b in zip(run, run[1:])]
    sig = math.sqrt(sum(d * d for d in diffs) / len(diffs) / 60.0)
    hf = max((window_end_ts - 2) - (t - 1), 0)
    v = (hf - 40.0 if hf >= 60 else hf ** 3 / 10800.0) + 1.0
    sd = math.sqrt(sig * sig * v + BASIS_NOISE ** 2)
    return {"zs": math.log(es / strike) / sd, "es": es, "basis": basis, "sigma_spot": sig,
            "spot": p_now * k, "n_known": n_known}


class SpotFairValueModel(FairValueModel):
    """fair_v3: spot-aware probit; falls back to the index-only model when the live
    price is missing or stale."""

    def __init__(self, coefs: Optional[dict] = None, spot_coefs: Optional[dict] = None,
                 blend: Optional[dict] = None):
        super().__init__(coefs)
        self.spot_coefs = dict(SPOT_DEFAULT_COEFS)
        if spot_coefs:
            self.spot_coefs.update({k: list(v) for k, v in spot_coefs.items() if len(v) == 3})
        self.blend = dict(BLEND_DEFAULT)
        if blend:
            self.blend.update({k: list(v) for k, v in blend.items() if len(v) == 3})

    @classmethod
    def load(cls, path: Path) -> "SpotFairValueModel":
        try:
            data = json.loads(Path(path).read_text())
            return cls(data.get("coefs"), data.get("spot_coefs"), data.get("blend"))
        except Exception:
            return cls()

    def prob_up_spot(self, index_points: Sequence, spot_points: Optional[Sequence], strike: float,
                     window_end_ts: int, now_ts: int, horizon: Optional[str] = None) -> tuple[Optional[float], str]:
        """(P(Up), source) where source is 'spot' or 'index' (fallback)."""
        fi = features(index_points, strike, window_end_ts, now_ts)
        fs = spot_features(index_points, spot_points, strike, window_end_ts, now_ts) if spot_points else None
        if fs is not None and fi is not None:
            b = self.spot_coefs.get(str(horizon), self.spot_coefs.get("15m"))
            x = b[0] + b[1] * max(-30.0, min(30.0, fs["zs"])) + b[2] * max(-30.0, min(30.0, fi["z"]))
            return min(1 - 1e-6, max(1e-6, norm_cdf(x))), "spot"
        return self.prob_up(index_points, strike, window_end_ts, now_ts, horizon), "index"


def _logit(p: float) -> float:
    p = min(1 - 1e-4, max(1e-4, p))
    return math.log(p / (1 - p))


def blend_prob(p_model: float, up_ask: Optional[float], down_ask: Optional[float],
               coefs: Optional[Sequence[float]]) -> Optional[float]:
    """Combine the model with the market mid. Returns None when the book is unusable
    (missing side or crossed: up_ask + down_ask < 1 is not a real two-sided book)."""
    if coefs is None or p_model is None or up_ask is None or down_ask is None:
        return None
    if up_ask + down_ask < 1.0 - 1e-9:
        return None
    mid = (up_ask + 1.0 - down_ask) / 2.0
    if not 0.0 < mid < 1.0:
        return None
    a, b, c = coefs
    x = a + b * _logit(mid) + c * _logit(p_model)
    return 1.0 / (1.0 + math.exp(-max(-40.0, min(40.0, x))))

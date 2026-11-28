#!/usr/bin/env python3
"""Fit the fair-value coefficients written to data/models/fair_v2.json (paper research).

Inputs: research datasets built from the research-data branch (official 1 s index,
Binance 1 s spot, 1-minute market prices). Run from the research workspace:
    python scripts/fit_fair_model.py --index-ds idx_ds.pkl --spot-ds spot_ds.pkl \
        --snap snap_feat.pkl --out data/models/fair_v2.json

Three layers (see docs/MODEL.md):
  coefs[h]      index probit   P = Phi(b . [1, z, zm10, zm30, zm60, zm300])
  spot_coefs[h] spot probit    P = Phi(b . [1, zs, z])
  blend[h]      market blend   P = sigmoid(a + b*logit(mid) + c*logit(P_spot))
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone

import numpy as np
import pandas as pd
from scipy.optimize import minimize
from scipy.stats import norm

FEATS = ["z", "zm10", "zm30", "zm60", "zm300"]


def probit(X, y, l2=1e-4):
    def f(b):
        p = np.clip(norm.cdf(X @ b), 1e-9, 1 - 1e-9)
        return -(y * np.log(p) + (1 - y) * np.log(1 - p)).mean() + l2 * (b[1:] ** 2).sum()
    return minimize(f, np.zeros(X.shape[1]), method="BFGS").x


def logit_fit(X, y, l2=1e-4):
    f = lambda b: (np.logaddexp(0, X @ b) - y * (X @ b)).mean() + l2 * (b[1:] ** 2).sum()
    return minimize(f, np.zeros(X.shape[1]), method="BFGS").x


def lg(p):
    p = np.clip(p, 1e-4, 1 - 1e-4)
    return np.log(p / (1 - p))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--index-ds", required=True)
    ap.add_argument("--spot-ds", required=True)
    ap.add_argument("--snap", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    I, S, M = pd.read_pickle(a.index_ds), pd.read_pickle(a.spot_ds), pd.read_pickle(a.snap)
    out = {"coefs": {}, "spot_coefs": {}, "blend": {}, "n": {},
           "fitted_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    I = I.dropna(subset=FEATS)
    b = probit(np.c_[np.ones(len(I)), I[FEATS].values], I.y.values.astype(float))
    out["coefs"]["all"] = [round(float(v), 4) for v in b]
    for h in ["5m", "15m", "1h"]:
        d = I[I.horizon == h]
        if len(d) > 5000:
            b = probit(np.c_[np.ones(len(d)), d[FEATS].values], d.y.values.astype(float))
            out["coefs"][h] = [round(float(v), 4) for v in b]
        s = S[S.horizon == h].dropna(subset=["zs", "z"])
        if len(s) > 5000:
            bs = probit(np.c_[np.ones(len(s)), s[["zs", "z"]].values], s.y.values.astype(float))
            out["spot_coefs"][h] = [round(float(v), 4) for v in bs]
            m = M[M.horizon == h].dropna(subset=["zs", "z"])
            if len(m) > 1500:
                ps = norm.cdf(np.c_[np.ones(len(m)), m[["zs", "z"]].values] @ bs)
                mid = (m.up_ask.values + 1 - m.down_ask.values) / 2
                X = np.c_[np.ones(len(m)), lg(mid), lg(ps)]
                bb = logit_fit(X, m.y.values.astype(float))
                out["blend"][h] = [round(float(v), 4) for v in bb]
            out["n"][h] = {"index": int((I.horizon == h).sum()), "spot": int(len(s)), "market": int((M.horizon == h).sum())}
    with open(a.out, "w") as f:
        json.dump(out, f, indent=2)
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()

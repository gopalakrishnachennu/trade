# Fair-value model and decision rule (fair_v3 + market blend)

Paper trading only. Everything here was measured on data in the `research-data`
branch (official 1 s index from Sep 30, Binance 1 s spot from Oct 20, 1-minute
market prices Nov 18–27, 2026).

## 1. What actually settles a market (verified)

The Asset Prices API 1 s series is already the official statistic
`A(t)` = 60-second rolling average of the CF Benchmarks real-time index.

| quantity | definition | check |
|---|---|---|
| strike `K` | `A(T0 − 1)` | 1416/1416 match |
| settlement `S` | `A(T1 − 1)` | 2011/2011, and 5563/5563 in the market set |
| outcome | Up iff `S ≥ K` | |

The old bot settled on the mean of the last 60 prints, which agreed only 95.1% of the time.
`executor.settlement_value()` now uses `A(T1 − 1)`.

## 2. Why the old model was overconfident

`A` is a 60 s moving average, so its 1-second changes are smoothed: lag-1 return
autocorrelation is 0.988. A volatility estimated from 1 s changes is far too small. The
old estimator sat on its floor 99.9% of the time and gave, for example, a 0.3% chance
where the true frequency was 3.2%.

Correct per-second variance of the underlying price, from `k`-second changes of `A`
(k ≥ 60):

    sigma^2 = Var(ΔA_k / A) / (k − W/3),   W = 60

Variance of the remaining path of a moving average with `h` seconds left:

    veff(h) = h − 2W/3              h ≥ W
    veff(h) = h^3 / (3 W^2)         h < W

## 3. Variables

Dependent variable: `y = 1{S ≥ K}`, i.e. the market resolves Up.

Independent variables (all known at decision time `t`):

| symbol | meaning |
|---|---|
| `z = ln(A_t/K) / (sigma·sqrt(veff(h)))` | distance to strike in standard deviations |
| `zm10, zm30, zm60, zm300` | momentum of `A` over 10/30/60/300 s divided by its sd |
| `zs` | live-spot z-score (below) |
| `mid = (up_ask + 1 − down_ask)/2` | the market's own probability |
| `h = T1 − t` | seconds left |
| horizon, asset | 5m/15m/1h; btc/eth/sol/xrp |

Parameters: `W = 60`; `theta = 0.095` (fee); the per-horizon coefficients in
`models/fair_v2.json`; `min_edge`; `max_ask`; sizing (Kelly fraction, caps).

## 4. Models

**fair_v2, index only (probit):**

    P_idx = Phi(b0 + b1 z + b2 zm10 + b3 zm30 + b4 zm60 + b5 zm300)

Brier score 0.149, against 0.155 for the old model.

**fair_v3, live spot:** `A` lags the real price by about 30 s, because it is an average.
With live spot `P` (Coinbase), the final average can be estimated as:

    E[S] = basis · ( Σ known seconds of the final window + n_future · P_now ) / 60
    sd   = sqrt( sigma_spot^2 · v + (1.5e-4)^2 )
    zs   = ln(E[S]/K) / sd
    P_spot = Phi(c0 + c1 zs + c2 z)

`ln(P/A)` predicts the next-minute change in `A` with correlation 0.63–0.67. If spot is
older than 5 s, the model falls back to fair_v2.

**Market blend (used for decisions):**

    p = sigmoid( b · logit(mid) + c · logit(P_spot) )

1h coefficients: `b = 0.76`, `c = 0.41`, intercept fixed at 0. Because `b + c > 1`, the
blend is more confident than either input when the two agree.

## 5. Decision rule (strategies/fair_blend.yaml)

    cost = ask + theta · ask · (1 − ask)
    edge = p_side − cost
    trade if  edge ≥ 0.06  and  horizon == 1h  and  up_ask + down_ask ≥ 1
              and  ask ≤ 0.92  and  the usual liquidity, timing and risk rules pass

Break-even win rate equals `cost`. For example, at an ask of 0.80 you must win more than
81.5% of the time. Sizing is fractional Kelly, `f = (p − cost)/(1 − cost) × 0.25`, with
the existing caps.

## 6. Evidence and honest limits

- The market is about as accurate as the model. Over all snapshots, Brier scores are
  0.1496 (market mid), 0.1503 (spot model) and 0.1497 (blend). There is no broad edge.
- Buying favourites blindly loses after fees and 1¢ slippage, in every price band and
  every horizon (−1¢ to −9¢ per contract).
- The historical `ask` field is a 1-minute price series, not an executable book. 3.4% of
  snapshots had `up + down < 1`, which is impossible for a real book, and those produced
  two thirds of the apparent edge. With consistent books only, the 1h blend at
  edge ≥ 0.06 made +13¢ ± 4.6¢ per contract on 51 trades (daily walk-forward, 5/7 days
  positive). That is about 2.7 standard errors, on a threshold chosen after looking at
  the data.
- 5m and 15m showed no edge, so their thresholds are set to 0.99. They are still
  evaluated and logged.
- Research used Binance spot. The bot uses Coinbase spot, because Binance.com is blocked
  from the server. The basis term absorbs the level difference, but this needs live
  confirmation.

**Verdict:** this is a candidate edge to prove in live paper trading, not a proven edge.
Promote it only after about 150 or more live paper trades on 1h with a positive mean
whose 95% interval excludes zero.

## 7. Reproduce

    scripts/fetch_index_history.py / fetch_market_history.py / fetch_binance_1s.py   # data
    scripts/fit_fair_model.py --index-ds ... --spot-ds ... --snap ... --out models/fair_v2.json

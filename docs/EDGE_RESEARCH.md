# Edge research — Nov 24–25, 2026 archives

Paper research only. This is what the stored data says about where profit could come from, what it does not say, and the rules the bot should follow while we find out. Re-run every number on new data with:

```bash
PYTHONPATH=src python scripts/edge_report.py --data data            # or an extracted archive folder
```

## Data used

- Archives `part-0001` and `part-0002` (Nov 24 11:10 ET → Nov 25 12:05 ET), pulled to the Mac.
- 89,548 evaluation rows across 1,416 markets (BTC, ETH, SOL, XRP × 5m / 15m / 1h).
- 190 settled main-book trades and 4 shadow books.
- **Only 342 markets have a known outcome** (from `SETTLED` log lines), because outcomes were recorded only for markets some book traded. That is the main limit on everything below, and the reason `data/outcomes.csv` now exists.

## What happened

| | trades | P&L | fees | win rate |
|---|---|---|---|---|
| Main book | 190 | **+$68.93** | $94.32 | 61.6% |
| Shadow `baseline` | 132 | +$65.96 | $65.54 | 49.2% |
| Shadow `high_conviction` | 83 | +$19.46 | $43.04 | 62.7% |
| Shadow `late_window` | 138 | +$119.00 | $57.00 | 53.6% |
| Shadow `favorite` | 154 | −$120.18 | $73.21 | 68.8% |

Fee-aware walk-forward replay of the same two days (fixed stake, proxy outcomes): `baseline` −$1,038, `high_conviction` +$416, `late_window` −$109, `favorite` +$758, `favorite_band` +$138.

**The live books and the replay disagree in sign for `favorite` and `late_window`.** At this sample size no strategy is distinguishable from noise. Fees took more than half of the main book's gross profit.

## Findings (official/log outcomes only, one entry per market)

1. **Fees bite hardest where the bot trades.** Fee per contract = 0.095 × p × (1 − p): 2.4¢ at 50¢, 0.5¢ at 95¢. The bot mostly trades 40–70¢, where the market is also most accurate.
2. **The model is over-confident at the extremes.** Where the model said ~97%, the side won ~92% and the market priced ~89%. Where it said ~3%, the result was ~7% and the market ~9%.
3. **Model vs market accuracy is a wash.** Brier (lower is better): market mid 0.179, model 0.184, 30–50% blend 0.179. The model adds little beyond the price.
4. **A 50/50 model–market blend did not make money.** Trading when the blend beat ask + fee by ≥ 2¢ lost 2.7¢/contract (−7.2¢ on Nov 24, −1.4¢ on Nov 25). An earlier, more positive result counted several snapshots per market, which is not how a strategy trades. No strategy uses the blend by default.
5. **Favourite-longshot bias: the only pattern consistent with outside research.** Buying the first time a side trades 92–97¢ (spread ≤ 3¢) won **96.1%** against a break-even of ~94.7%: **+1.4¢ per contract ± 1.3¢**. Nov 24 −1.2¢, Nov 25 +2.2¢. Longshots below 10¢ lost 2.5–6¢ per contract. The same bias is documented on 300,000+ Kalshi contracts (Bürgi, Deng & Whelan, *Makers and Takers: The Economics of the Kalshi Prediction Market*, 2025), which also finds it shrinking over time.
6. **Losses cluster.** Favourite-band losers came in groups: SOL+ETH in the same minute, BTC+ETH on the same 1h window. Correlation, not single trades, is the real risk.

### A labelling trap to avoid

Dropping markets that finished within a few basis points of the strike (because the outcome is uncertain from spot alone) pushed the favourite band to a fake 98% win rate. Close finishes are exactly where favourites lose. Count them, or use official outcomes. `edge_report.py` uses official/log outcomes only unless you pass `--proxy`.

## The rules and the maths

- **Break-even win rate = price + fee per contract.** At 94¢ you need > ~94.5%. Your edge is only the gap above that.
- **EV per contract = win rate − price − fee.** Realistic targets are +1 to +3¢. Paper fills assume you always get the ask; 1–2¢ of real slippage erases most of that.
- **Do not size with Kelly yet.** At a 94.5¢ price, Kelly bets ~60% of bankroll if the true win rate is 98%, ~20% at 96%, and 0% at 95%. A one-point estimation error swings it from huge to nothing. Use a flat stake until the edge is measured.
- **Sample size needed.** To show a 1.5-point edge at a ~96% win rate with 2 standard errors you need about 4 × 0.96 × 0.04 / 0.015² ≈ **700 independent trades**, and more because coins move together. Plan for **1,000+ settled trades** per strategy before trusting it.
- **Cap correlated risk.** At most 2 open positions in the same direction and 1 per coin (now in `strategies/default.yaml`).
- **Kill rule, decided in advance.** After 500 settled trades, if a strategy's win rate is not at least 1 point above its break-even, switch it off. Do not tune it until it looks good.
- **One change at a time.** The learning layers (pattern, bandit, rules lab) are frozen to shadow until official outcomes cover 1,000+ trades; then enable one, measure, and only then the next.

## What changed in the code (2026-11-28)

See CHANGELOG. In short: outcome recorder for every market, `favorite_band` shadow-only research book, `blend_w` / `max_spread` / `stake_usd` params, correlation caps, fee-aware Kelly on fills (it was ignoring fees), pattern layer frozen to shadow, and `scripts/edge_report.py`.

## Next steps

1. Deploy, then confirm `data/outcomes.csv` grows by roughly 4 coins × (12 + 4 + 1) = 68 rows per hour.
2. Let every shadow book run 1–2 weeks without changes.
3. Re-run `edge_report.py` weekly. Promote nothing until a rule is positive on every week and ≥ 2 SE overall.
4. Later: test posting limit orders (maker) instead of taking the ask. The Kalshi research finds makers and takers end up with different results, but maker fills are hard to simulate honestly on paper.

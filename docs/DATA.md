# What the bot saves (paper research)

All under `data/` on the server. `data/research/` is also pushed daily to the
`research-data` branch on GitHub.

## Live recorder: `data/research/live/YYYY-MM-DD/` (UTC day, gzip CSV)

Written by the `recorder` process (non-critical; it never trips HALT). These streams
are the ones that **cannot be downloaded again later**, so they are recorded as they
happen.

| file | every | columns |
|---|---|---|
| `index_1s.csv.gz` | 1 s | ts, asset, close (official 60 s-average index) |
| `spot_1s.csv.gz` | 1 s | ts, asset, price (Coinbase mid) |
| `books.csv.gz` | each book snapshot (~6 s per market) | ts, slug, up/down bid/ask, sizes, last trade, top 5 bid and offer levels (`price:qty\|...`) |
| `signals.csv.gz` | 5 s per market and side | ts, slug, asset, horizon, side, seconds left, strike, index, live spot, model P (final), model P (before the market blend), model source, ask, edge, spread, liquidity, vol, passed, strategy, first reject reason |
| `markets.csv.gz` | once per market (again when the strike appears) | slug, asset, horizon, window start/end, strike, first seen |

Expected size: about 10–20 MB a day. Writing stops if free disk drops below 2 GB.
Each night, yesterday's files are recompressed into a single gzip stream.

## Daily backfill (after 00:20 UTC)

- `data/research/index_1s/` is the official 1 s index history (`scripts/fetch_index_history.py`, resumable).
- `data/research/market_1m/` and `market_5m/` are the 1-minute Up/Down price history per market (`scripts/fetch_market_history.py`; timestamps are bucket starts, so shift them +60 s).
- After the backfill, `data/research` is pushed to GitHub (`/root/push_research.sh`).

## Trading records (written by the trading workers)

| file | content |
|---|---|
| `paper_trades.csv` / `paper_trades.sqlite` | every paper order: price, fee, model P, edge, strike, result, P&L |
| `outcomes.csv` | settlement of every market: strike, settlement price, result |
| `evaluations.csv` | rule evaluations with reject reasons |
| `quotes.csv` | best bid/offer per book poll (rotated daily into `archive/`) |
| `fill_quality.csv` | quote age and ask at every fill or stale-quote skip |
| `equity.csv` | cash, exposure, realised P&L, equity every 2 s |
| `strategies/` | active strategy, decisions log, shadow-book metrics |
| `archive/` | compressed rotations of the large CSVs |

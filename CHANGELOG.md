# Changelog

All times ET.

## 2026-11-25 (morning) — active position management (paper)

- Position manager re-scores every open paper position each tick and can sell at the best bid when the net bid (minus the official taker fee and visible depth) beats the EV of holding a shrunk model P. Hysteresis, a minimum hold, and a hard ban on stale data or HALT auto-exits prevent churn and fail-closed mistakes. Take-profit, trailing, model-P collapse, and a near-expiry vol guard are composable. Default `exits.mode` is off or shadow until fee-aware replay beats hold-to-settle.
- Full top-of-book bids and sizes are now recorded to `data/quotes.csv` (~2s). Historical replay reconstructs bids from evaluation ask+spread.
- Payoff-aware entry ranking (better win/loss at equal EV) and an optional max-loss cap as a fraction of bankroll / session gains. Fractional Kelly already uses the true payoff ratio (W = 1 − price − fee).
- Dashboard: open positions show live bid vs hold EV vs sell EV and the exit decision; an exits blotter logs real and shadow exits.
- Re-entry after an exit in the same window requires a cooldown and a fresh edge, and never flips side. Exit fee is charged once; settlement of an exited position does not charge a third fee.

## 2026-11-28 — Edge research: outcome recorder, favourite-band research book, correlation caps, fee-aware sizing

Based on the Nov 24–25 archives (docs/EDGE_RESEARCH.md). Paper only; no hard cap loosened.

- **Outcome recorder** (`src/polymarket_bot/outcomes.py`): the strategy lab writes the official settlement of every discovered market to `data/outcomes.csv`. Before this, only markets some book traded had a known outcome (342 of 1,416), which made honest backtests impossible. Walk-forward now prefers these official outcomes over the spot-near-close proxy (wrong on ~3% of markets, all close finishes).
- **`favorite_band`** shadow-only research book: side priced 92–97¢, spread ≤ 3¢, flat $25 stake. Tests the favourite-longshot bias. Cannot become active (INVARIANTS 6b).
- **New strategy params**: `blend_w` (model/market blend), `max_spread` (tighten only), `stake_usd` (flat stake, still inside hard caps).
- **Correlation caps**: `risk.max_same_side_positions: 2`, `risk.max_positions_per_asset: 1` in the default YAML (code default 0 = off).
- **Fix: Kelly ignored fees on fills.** Execution and shadow books built the fill signal with `fee_per_contract = 0`; signal dicts now carry the fee and sizing uses it. Slightly smaller stakes.
- **Pattern layer frozen to shadow** for every strategy (was active for `high_conviction` and `favorite`). With ~200 settled trades the learning layers mostly fit noise; the live `favorite` shadow book lost $120 on the same two days its replay made $758. Note: a Controls overlay on the droplet overrides YAML; check `/api/controls` after deploy.
- **`scripts/edge_report.py`**: stdlib-only, re-runnable test of market calibration, model vs market Brier, the favourite band and the blend rule, split by day, official/log outcomes only by default.

## 2026-11-25 (05:10+) — Activate verified rules; per-strategy pattern; safety demotion

- Manually activated the walk-forward-verified skip rules (`skip-mid-prob-0.4-0.5`, `skip-mom-window-chop`, `skip-15m-against-mom-1m`, and `skip-late-chop` if it still beat the gate). They run in `rules_lab.mode=active`. Auto-promote stays **off**. Bandit and calibration stay **shadow**. Hard caps and HALT invariants are unchanged (paper only).
- Pattern layer is now **per-strategy**: `high_conviction` and `favorite` are `active`; `baseline` stays `shadow` (small P&L lift, worse drawdown); `late_window` stays `shadow` (P&L collapsed). Global `patterns.mode` remains `shadow`.
- Automatic safety demotion: if an active rule or the pattern layer underperforms its shadow champion by more than `demote_margin_usd` (default $20) over `demote_min_trades` (default 20) trades, it is reverted to shadow and logged. A profit-lock floor breach caused by a pattern size-up also reverts pattern to shadow.
- `scripts/replay.py` prints a fee-aware **combined vs previous** walk-forward (entry-time features + active rules + per-strategy pattern).

## 2026-11-25 (04:20+) — Entry-time path features and analyst shadow rules

- Added **entry-time** path features, computed only from index ticks at or before the decision: `mom_1m`, `mom_3m`, `mom_window` (log return in σ units, signed so + means the move agrees with the bet side), `strike_cross_count`, and `drift_dir` / `signed_drift` (index vs strike). These are the actionable versions of the hindsight “against trend” / “last-minute flip” labels.
- Features are backfilled from stored evaluation ticks (walk-forward, no lookahead) and computed live from the index-feed history. They are on the rules-lab DSL allowlist. Missing values do not match a rule.
- `scripts/entry_feature_report.py` prints win rate and fee-aware net EV by those buckets (and minutes_left, model P) per horizon.
- Analyst rules that pass a walk-forward backtest (better net P&L, drawdown not worse, adequate n) are submitted with `propose_rule.py` and stay in **shadow** (auto-promote remains off). First three: `skip-mid-prob-0.4-0.5`, `skip-mom-window-chop`, `skip-15m-against-mom-1m`.
- Execution still starts `HeartbeatKeeper` before any learning backfill.

## 2026-11-25 (04:00+) — Phase 6: loss attribution, counterfactual learning, calibration, contextual bandit, rules lab

Phase 6 **extends** the Phase 4 pattern layer and the Phase 5 risk stack; it does not replace them. Every new feature is switchable `off` / `shadow` / `active` from versioned config and Controls (no redeploy). Defaults are **shadow**. Paper only.

- **Loss attribution** (`src/polymarket_bot/attribution.py`): every settled trade is tagged with deterministic reason categories (fee-eaten thin edge, late entry, last-minute flip, high-vol regime, against trend/momentum, model miscalibration by P bucket, low depth/spread; wins get strong-edge / with-trend / etc.) from stored features plus the reconstructed index path. Existing settled trades are backfilled. Dashboard: `/attribution` (LOSSES) with counts, P&L by reason, and fees paid on losers. SQLite table `trade_attribution`.
- **Counterfactual learning**: the ~48k stored evaluation rows (including NO TRADE) are scored for what they would have earned net of taker fees at the recorded ask. That stream is ingested into `PatternStore` as a separate, lower-weighted evidence channel (`patterns.cf_weight`, default 0.25). Walk-forward only (`settle_ts` must already have passed; no lookahead). Real-fill posteriors are unchanged when `cf_weight = 0`.
- **Calibration** (`src/polymarket_bot/calibration.py`): reliability buckets, Brier and log loss, per asset×horizon. Pure-Python isotonic (PAV) or Platt, fitted per asset|horizon, saved at `data/patterns/calibration.json`. Default `shadow`. **Active mode may only tighten** — sized p = min(raw, calibrated), which can only shrink Kelly and can only make `edge_after_fees` smaller. A raw min-edge fail can never be rescued. Shown on the Patterns page.
- **Contextual bandit** (`src/polymarket_bot/bandit.py`): Thompson sampling over contexts (asset, horizon, hour bucket, vol regime, distance-σ, edge, minutes-left) with hierarchical shrinkage from the existing Beta/EV layer. Actions: skip / 0.5× / 1× / 1.5× Kelly, still inside hard caps. Online update after every settlement. Default `shadow` logs would-have decisions and counterfactual P&L. Objective is fee-aware net P&L per dollar staked. Shown on the Patterns page. `compose_learning` takes the min of active multipliers; any active skip wins.
- **Rules lab / analyst proposals** (`src/polymarket_bot/rules_lab.py`): a structured rule DSL (allowlisted context features → skip or size_mult in [0.25, 1.50]). Rules cannot set mode, caps, the session loss limit, the rolling HALT, or paper-only. `scripts/analyst_snapshot.py` prints a compact JSON brief (attribution, calibration, best/worst contexts with n and CI, bandit shadow, active rules). `scripts/propose_rule.py` submits a rule with a rationale; it is walk-forward backtested automatically, then placed in shadow. Promotion requires ≥ 30 live shadow trades, better net P&L than the champion, and drawdown not worse. Auto-promote is off; auto-demote is on. Manual approve/reject is on `/rules-lab`. The existing LLM reviewer uses the same `enqueue_proposal` queue when a key is added later (`rule_proposals` in the reply).
- **Safety**: learning cannot loosen hard caps, the session loss limit, the rolling HALT, paper-only, or fail-closed. Learning failures are events, not HALTs. Execution starts `HeartbeatKeeper` before the Phase 6 backfill so a long CF ingest cannot trip `stale_heartbeat`. Documented in INVARIANTS and covered by Phase 6 tests.
- **Replay**: `scripts/replay.py --all` now also prints the fee-aware calibration report and a Thompson bandit walk-forward (shadow vs active) on the same tape.

## 2026-11-25 (03:20+) — Phase 5: session P&L, escalating cooldowns, rolling 24h HWM HALT

- **Session-based daily P&L and loss limit** (`risk.window_mode: calendar_day` is now the default; `rolling_24h` remains available in Controls):
  - Today's P&L, the session profit target, and the −10 % session loss limit reset at midnight ET.
  - Lifetime equity, cash, win rate, profit factor, drawdown, the equity curve, and the pattern store stay continuous (Phase 4 accounting is unchanged).
- **Profit lock is now an escalating cooldown**, replacing the sticky full-session `STOPPED_FLOOR` / LOCK STOP:
  - Once the session target is hit the bot is **LOCKED-HALF**: floor = 70 % of the session peak gain (ratchets up only), trading at 0.5× Kelly.
  - Floor breach 1 pauses new entries for 60 minutes; breach 2 for 120 minutes. After each cooldown it resumes at 0.5× Kelly with the floor re-armed from current session P&L (peak tracking restarts from that baseline).
  - Breach 3 (configurable `max_breaches`, default 3) is a **SESSION STOP** for the rest of the calendar day. The third cooldown duration (240 min) is reserved if `max_breaches` is raised.
  - Everything (breach count, floor, peak, cooldown) resets at the session boundary.
  - Configurable via versioned config and Controls: `max_breaches`, `cooldown_1_min`, `cooldown_2_min`, `cooldown_3_min`.
  - Lock state is a pure function of the session's settlements plus `now`, so a process restart reproduces it exactly and it cannot go stale. No side file is used.
- **Rolling 24h safety guard** (`risk.rolling_guard`, on by default):
  - If equity is 10 % below its high-water mark at any point in the trailing 24 hours (the window spans midnight), the bot raises a fail-closed `rolling_drawdown` HALT that only `scripts/reset_halt.sh --yes` can clear.
  - This is independent of the per-session −10 % loss limit. A recovered historical dip does not trip; only current equity vs the lookback HWM does.
- **Dashboard** risk phases are now `TRADING` / `LOCKED-HALF` / `COOLDOWN` / `SESSION STOP` / `HALT`, with the reason, a countdown to resume, breach count (n/3), session floor and peak, and distance to the rolling-guard trigger. Verdicts use the same wording (e.g. "cooldown after floor breach 1/3, resumes 4:15 AM ET").
- **Tests & replay**: Phase 5 tests cover cooldown expiry and resume, escalation to session stop, the re-armed floor, midnight breach reset, the rolling guard across midnight, no false trigger on the current ~3.4 % drawdown, and restart persistence. `scripts/replay.py` compares the old sticky full-session floor stop with the new cooldown design on all recorded history.

## 2026-11-25 (00:10+) — Phase 4: continuous accounting, rolling 24h risk window & pattern learning

- **Root-cause fix (midnight reset & stale LOCK STOP)**:
  - Fixed `analytics.ledger_bundle` and `risk.restore_state` so account equity, cash, P&L, fees, staked total, win rate, profit factor, drawdown, and the equity curve are **continuous lifetime metrics** that never reset at midnight ET. Today's P&L and bets are displayed separately (`Today's P&L (ET)`).
  - Fixed `RiskManager.apply_daily_halts` to clear `kill_reason = None` when the active risk window turns over, eliminating the stale `STOPPED_FLOOR` (`LOCK STOP`) carry-over across days.
- **Configurable risk windows (`rolling_24h` default / `calendar_day` option)**:
  - Replaced the hard midnight ET reset with a rolling 24-hour window (`risk.window_mode: rolling_24h`, `risk.window_hours: 24.0`), controllable live via the Controls panel (`window_mode`).
  - Profit-lock target and −10 % loss limit are now measured against **equity at the start of the active window**, not a fixed $1,000.
  - `scripts/daily_report.py` remains reporting-only and now displays continuous equity entering the day alongside that day's activity.
- **Bayesian pattern learning (`src/polymarket_bot/patterns.py`)**:
  - Logs full context features (`asset`, `horizon`, `hour_et`, `hour_bucket`, `weekday`, `minutes_left`, `distance_sigma`, `vol_regime`, `model_prob`, `ask`, `edge`, `spread`, `depth`, `strategy`, `outcome`, `pnl_usd`) to `data/patterns/evaluations.jsonl`, `data/patterns/store.json`, and SQLite `trade_patterns`.
  - Computes hierarchical Beta-Binomial win-rate and shrunk EV posteriors (`asset|horizon|hour_bucket` → `asset|horizon` → global).
  - Runs in `shadow` mode by default (logs counterfactuals and verdict checklist rows without altering live sizing); supports `active` (`[0.25×, 1.50×]` Kelly multiplier within hard caps + skip when `n ≥ min_samples` and `post_ev ≤ -2%` with `ev_ucb < 0`) and `off` via Controls.
  - Added `/patterns` dashboard page and `/api/patterns` endpoint with 24h × asset/timeframe heat map, dimension breakdown tables, and recent trade features.
  - Added pattern summary context to `reviewer.build_payload` (promotion gate remains 100 % rule-based).
- **Walk-forward validation & tests**:
  - Updated `scripts/replay.py` with zero-lookahead walk-forward simulation (`Pattern OFF` vs `Pattern ON`) and `--all` flag.
  - Added Phase 4 unit and midnight-rollover simulation tests (`tests/test_phase4.py`).

## 2026-11-24 (evening) — extension release

- **Profit lock**:
  - After the daily target is hit, the bot locks a floor at 70 % of the peak gain. The floor ratchets up, and trading continues at 0.5× Kelly.
  - It stops only at the floor or at the −10 % loss limit.
  - Optional adaptive target from the 7-day win rate, edge and volatility, clamped to 3–10 %.
  - Configurable in Controls. The KPI strip and the equity chart show the target, peak, floor and mode.
- **Health**:
  - About 20 components, split into critical (latch HALT after 2 consecutive failures) and non-critical (alert only).
  - Disk-full halt, memory/swap, NTP drift, sqlite integrity, ledger freshness, TLS expiry, dashboard, archive, sync acks, LLM reviewer and alerts.
  - New `/health` page, a health pill on every page, `/healthz` and Prometheus `/metrics`.
  - Execution halts itself if the watchdog stops beating.
- **Strategy lab**:
  - `baseline`, `high_conviction`, `late_window` and `favorite`, each in a shadow paper book with P&L, win rate, Brier, calibration, profit factor and drawdown.
  - The active strategy drives the main book, and engine and execution must agree on it before a fill.
- **Reviewer and gate**:
  - Hourly and on-demand reviews, with an LLM (optional) or a deterministic ranking.
  - A deterministic promotion gate, manual approve/reject, and a full decision log with CSV export.
- **Integrations**: OpenAI, Anthropic, Gemini, xAI, OpenRouter and custom OpenAI-compatible providers. Keys are encrypted at rest, mode 0600 and masked. Cursor is listed honestly as unusable.
- **Archiving**:
  - `part-NNNN-<range>.tar.zst` with a sha256 manifest at 300 MB.
  - The ledger stays continuous, with a VACUUM INTO snapshot in each part.
  - Ack-gated pruning, the Archives page, and a Mac pull script with a launchd template.
  - The bus now keeps every rotated event file (previously `.jsonl.1` was overwritten).
- **Extras**:
  - Telegram/email alert hooks (disabled until configured).
  - CSV exports and the daily report in the dashboard.
  - An offline replay runner (`scripts/replay.py`).
- **Docs**: README, ARCHITECTURE, HOW_IT_WAS_BUILT, OPERATIONS, TROUBLESHOOTING, STRATEGIES, EXTENDING, INVARIANTS, SECURITY.

## 2026-11-24 (17:00–17:35) — dashboard redesign

- KPIs from the sqlite ledger, uPlot charts, verdict reasons per market, versioned token-guarded paper controls, flatten with a typed confirmation, and an event stream.

## 2026-11-24 (afternoon) — fail-closed runtime and DigitalOcean deploy

- Separate processes under a supervisor and watchdog, a file bus, and the HALT latch with a CLI-only reset.
- A host-stall guard against false stale-heartbeat halts.
- Droplet deploy with systemd, Caddy (HTTPS) and a permanent sslip.io URL.

## 2026-11-24 (morning) — paper scaffold

- Discovery, official index and BBO polling, the rules engine, fractional Kelly, daily +5 % / −10 % stops, SQLite and CSV ledger, and the daily report.

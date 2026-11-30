# Live trading plan (real money)

Status: **PLAN ONLY. Nothing here is built yet.** Nothing in this plan is to be built or
switched on without the owner's explicit approval.

## 1. Decision: paper and live are two separate systems

Paper and live run **in parallel** and must **never be the same system**:

| | Paper (today) | Live (new) |
|---|---|---|
| Server | current droplet `polymarket-bot` | **separate droplet** (own IP, own firewall) |
| Code | `main` branch, deployed by commit | **only tagged releases** (`live-vX.Y.Z`), deployed by tag |
| Config | `config.yaml`, `strategies/*.yaml` | `live/config.live.yaml`, its own limits, own strategy params |
| Data | `data/` | `/var/lib/pm-live/` (own database, own ledger) |
| Secrets | none (no exchange keys) | API key only on the live server, root-readable file, never in git |
| Service | `polymarket-bot-*` | `pm-live-*` (own systemd units, own Linux user) |
| Dashboard | current | own URL, **red LIVE banner**, own login |
| HALT | `data/runtime/HALT.json` | its own latch; a paper halt never touches live and vice versa |

Rules:
- The live system **cannot read** paper config or data. The paper server **never holds** live keys.
- A strategy moves from paper to live only by an explicit **promotion**: a reviewed
  pull request that copies fixed parameters into `live/config.live.yaml` and creates a new
  release tag. There is no automatic link, no shared settings file, and no auto-promotion.
- Paper keeps running as the research lab. Live runs only promoted, frozen versions.

## 2. Go / no-go gate before any real money

All must be true:
1. 300+ paper trades on the strategy, with fresh-quote checks on, positive after fees,
   positive in most weeks.
2. 1+ week of **shadow mode** on the live server: real API connected, orders logged
   but not sent, and the would-be fills confirmed against the live book.
3. Every safety feature in sections 3–4 built and tested (section 6).
4. A written capital limit: money that can be lost in full, plus a daily and a total loss cap.
5. Account, API and jurisdiction eligibility confirmed by the owner. API keys created
   by the owner, with no withdrawal permission.

## 3. Live architecture

**Core (frozen; changes only through the protected process):** order manager, risk
limits, ledger, settlement, reconciliation, halt latch, secrets.

**Strategy (changes often):** model, thresholds, market selection. A strategy can only
*propose* an order. The core decides.

Hard limits in the core, which no strategy or dashboard setting can exceed:
- max $ per trade, per market, per day; max open positions; max price per contract
- max loss per day and in total; cool-down after N losses in a row
- max orders per minute

Order safety:
- unique client order ID per order (a retry never makes a duplicate)
- limit orders only, with a price cap; immediate-or-cancel; no market orders
- every exchange response written to an append-only ledger before acting on it

Reconciliation every 60 s: the bot's ledger vs exchange positions, orders and cash.
Any mismatch means halt plus an urgent alert.

## 4. Owner controls and alerts

Dashboard buttons (each with a confirmation): Pause, Resume, Cancel all orders, Close
all positions, Stake size (inside hard limits), Live ↔ shadow mode.
Kill switch from the phone (secure link or chat command).

Alerts (owner picks Telegram, email or push):
- **Urgent:** halt, reconciliation mismatch, near daily loss cap, stale feed, server down,
  API error spike.
- **Warning:** win rate below plan, losing streak above expected, quotes going stale,
  disk/memory low.
- **Info:** each fill and result; daily summary every morning.

## 5. Engineering process

- `main` is protected; every change goes on a branch → PR → automatic tests → owner approval → merge.
- Releases are tags. Deploy = move the server to a tag. **Rollback = one command to the
  previous tag.** Config is versioned in git too.
- Staged rollout for every change:
  1. tests;
  2. paper server 2–3 days;
  3. live shadow;
  4. live with tiny stakes for 1 week;
  5. normal size.
- Change log per deployment: what changed, why, test results, rollback point.

## 6. Testing

- **Unit:** every money calculation (fees, sizing, settlement, P&L, rounding).
- **Edge cases:** partial fill, rejected order, duplicate or late response, market closing
  mid-order, price exactly at strike, zero balance.
- **Failure:** API down/slow, network drop mid-order, restart with open position, disk full,
  clock skew, two copies running.
- **Replay:** new code vs old code on recorded days (`data/research/live`); decisions must match
  or the differences must be explained.
- **Stress:** all markets at once, bursts of updates, 24 h run without memory growth.
- **Daily automatic audit:** bot ledger = exchange statements.

## 7. Rules for AI coding tools (Claude Code etc.)

- A `CLAUDE.md` at the repo root gives the project map, architecture, protected paths
  and these rules. Every session reads it first.
- **Protected paths** (owner approval plus checklist required): `live/`, order manager,
  risk, ledger, settlement, reconciliation, secrets handling, deployment scripts.
- Normal work happens only in strategy/research folders.
- One PR = one purpose. It must have: tests for the new code, all tests green, a short
  explanation, a rollback note. No unrelated or unused code.

## 8. Timeline (after the data and strategy are settled)

| Week | Work | Money at risk |
|---|---|---|
| 1 | Repo structure, `CLAUDE.md`, branch protection, CI tests, release tags, rollback | $0 |
| 2 | Live server, order manager, ledger, reconciliation, hard limits, kill switch, alerts | $0 |
| 3 | Shadow mode on the live server | $0 |
| 4 | Tiny live stakes (~$1–2/trade), strict daily cap | very small |
| 5+ | Increase slowly, only if live matches paper | gradual |

## 9. Honest risks

- Paper fills are not real fills; real results can be worse.
- The `late_window` 5m profit is unproven. The current 1h strategy is about break-even on a small sample.
- Safety code prevents mistakes, not market losses.
- Not financial advice.

## 10. Owner decisions needed

- Live capital, daily loss cap, total loss cap.
- Alert channel.
- Confirmation of Polymarket US API trading eligibility; the owner creates the API key.
- Approval to start week 1.

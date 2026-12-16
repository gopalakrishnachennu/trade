# Paper bot HALT: stale execution heartbeat (14–16 Dec 2026)

## Incident status and scope

**Status at last dashboard check (16 Dec 2026, about 15:44 ET): paper trading
resumed, with long-term stability and ledger reconciliation still to be
verified.** The
public `/healthz` endpoint returned HTTP 200 with
`{"status":"OK","halted":false}` after manual reset and supervisor restart.
Before recovery it returned HTTP 503 with `{"status":"HALTED","halted":true}`.
The persisted reason was `stale_heartbeat (execution): heartbeat age 8.1s >
8.0s`. This is the **Polymarket US paper bot** on the
DigitalOcean `polymarket-bot` droplet. It is separate from both `pmlive-prod`
and the Poly-Trading repository's local paper implementation.

This record describes what is observed, what the code does, and how to recover.
The underlying cause of the missed beat remains **unconfirmed**. The narrow
supervisor journal and HALT file were examined, but execution logs and host
metrics have not yet established what delayed the beat. Do not label a host stall, API
call, disk problem, or worker defect as the root cause solely from the screen.

## Impact

- The fail-closed HALT prevented new simulated entries. The dashboard showed
  `PAPER ONLY`, 2,379 lifetime settled bets, no open exposure, and no bets in
  the current session. These are displayed values, not a ledger audit.
- The supervisor's watchdog heartbeat continued, while the trading-role
  heartbeats and market data aged. The dashboard remained reachable, which
  does **not** establish that the trading workers were running.
- No evidence in this incident indicates live orders. This repository forces
  paper mode; see `README.md` and `INVARIANTS.md`.

## Evidence and timeline

| Time (ET) | Observation | Source / limit |
| --- | --- | --- |
| 14 Dec, about 19:00:11 | `stale_heartbeat` latched for `execution` at 8.1 s against an 8.0 s limit | Dashboard event log; verify against `HALT.json` and `events.jsonl` on the droplet. |
| 14 Dec, about 19:00:17 | A `host_stall` event reported a 6.6 s scheduler gap | Dashboard event log. It appeared **after** the HALT event, so it does not by itself explain the earlier missed beat. |
| 16 Dec, about 15:25 | Dashboard still showed HALTED; trading-role data age was about 159,000 s and watchdog age about 0.1 s | User's screenshot. Approximate screen values, not process telemetry. |
| 16 Dec, 15:28 | Public health endpoint returned HTTP 503 and `HALTED` | Independent unauthenticated `curl` check. |
| 16 Dec, 15:40:01 | On the paper droplet, `HALT.json` contained the 14 Dec `execution` fault; supervisor and dashboard systemd units were both active | DigitalOcean web console; narrow supervisor journal confirmed the HALT at 19:00:11 and later scheduler gap at 19:00:17. |
| 16 Dec, about 15:43 | Ran `scripts/reset_halt.sh --yes && systemctl restart polymarket-bot-supervisor` on `/opt/polymarket-bot` | DigitalOcean web console returned `halt cleared`, echoed the prior `execution` fault, and returned to shell without an error. The script records a `manual_reset` event. |
| 16 Dec, 15:44:02 | Public `/healthz` returned HTTP 200, `OK`, `halted:false` | Independent unauthenticated `curl` check; this does not by itself prove all workers stay fresh over multiple windows. |
| 16 Dec, about 15:44:41 | Dashboard showed `TRADING`, `all components OK`, 0.1 s data age, trading worker heartbeats under 0.5 s, and `HALT latch: clear` | Authenticated paper dashboard. Its blotter showed one new simulated SOL 5m fill at 15:42:56, increasing lifetime bets from 2,379 to 2,380. This demonstrates workers resumed and paper execution occurred; it is not a ledger audit. |

The historical Claude project conversation also recorded a similar halt and a
manual recovery attempt. It mentioned clearing `HALT.json` and restarting the
supervisor, but did not prove the present incident's cause. The
**current supported path** in this repository is `scripts/reset_halt.sh --yes`
after diagnosis; see `OPERATIONS.md` and the script itself. Do not delete the
latch file by hand.

## Mechanism: why it stays halted

1. Each trading worker uses `HeartbeatKeeper` to refresh its heartbeat, even
   while its main thread waits on I/O (`src/polymarket_bot/runtime/heartbeat.py`).
2. `Watchdog.inspect()` requires `execution` to beat within 8.0 s by default
   (`src/polymarket_bot/runtime/watchdog.py`). At 8.1 s it returns
   `stale_heartbeat`; `check_and_trip()` writes the first fault to
   `data/runtime/HALT.json` (`src/polymarket_bot/runtime/interlock.py`).
3. The supervisor stops trading processes on a HALT and intentionally does
   not restart them. On restart, it reads the latch and leaves trading parked.
   The dashboard and watchdog can remain available (`supervisor.py` and the
   systemd unit). This explains the increasingly old data and why a dashboard
   refresh or service restart alone is insufficient.
4. The supervisor detects a scheduler gap of at least 5 s and skips watchdog
   inspection on that tick. In this incident the displayed `host_stall` event
   followed the HALT event; inspect the full logs before deciding whether host
   scheduling, file I/O, worker failure, or another issue was primary.

## Diagnostic procedure (read only; run on the paper droplet)

Do not put dashboard tokens, keys, full logs, or database dumps in Git, an AI
chat, or this RCA. Share redacted excerpts if help is needed.

```bash
cd /opt/polymarket-bot
date -Is
systemctl status polymarket-bot-supervisor polymarket-bot-dashboard caddy --no-pager
cat data/runtime/HALT.json
journalctl -u polymarket-bot-supervisor --since '2026-12-14 18:50:00' --until '2026-12-14 19:15:00' --no-pager
tail -n 100 data/runtime/execution.log
tail -n 100 data/runtime/events.jsonl
df -h /opt/polymarket-bot
free -m
timedatectl status
```

Confirm the latch timestamp and first reason. Look for an execution traceback,
worker exit, blocked file write, systemd restart, OOM event, high CPU or CPU
steal, disk pressure, and clock change in the same window. Compare the
execution heartbeat file's last timestamp and PID to the supervisor journal.
If the suspected cause is a host pause, check DigitalOcean droplet CPU and
memory graphs for that minute. `host_stall` is evidence of a later scheduling
gap; its timing must match the heartbeat miss to support causation.

## Recovery decision and procedure

1. Fix any active condition found above. If the ledger is corrupt or disk,
   memory, clock, or upstream data is still unhealthy, **leave HALT latched**.
   Follow `TROUBLESHOOTING.md` for `health_critical` and integrity failures.
2. Preserve the latch reason and a small redacted log excerpt in the incident
   record. Verify the paper-only config and the absence of a second supervisor
   before resetting. A restart is only needed if the supervisor is down.
3. On the paper droplet, use the supported manual command:

   ```bash
   cd /opt/polymarket-bot
   scripts/reset_halt.sh --yes
   ```

   The script reads the previous reason, clears the latch and writes a
   `manual_reset` event. A running supervisor notices the reset, clears old
   heartbeat/snapshot files and starts fresh trading workers. If the
   supervisor is stopped, start it through systemd after diagnosing why.
4. Confirm `systemctl status polymarket-bot-supervisor` is active; `/healthz`
   reports OK or DEGRADED rather than HALTED; discovery, feeds, engine and
   execution have fresh heartbeats; data age falls; the market window is
   current; and no new HALT appears over multiple windows. Reconcile paper
   positions and cash against the paper ledger before claiming normal service.
   A green badge alone is insufficient.
5. If HALT returns, retain the new reason and timestamps, keep it latched,
   and investigate the new fault. Do not loop resets.

## Prevention and follow-up

- Add an external alert for `/healthz` HTTP 503 / HALTED, since a responsive
  dashboard masked the stopped paper workers for roughly two days. The
  existing bot sends a HALT alert; verify delivery and routing before adding
  another channel.
- Correlate worker heartbeat gaps with scheduler, CPU, memory, disk and
  DigitalOcean metrics. Confirm whether the 8 s threshold is appropriate from
  observed load before changing it; widening it without evidence weakens the
  fail-closed guard.
- Verify the droplet's deployed code version against the repository before
  any code change. The current repository has a heartbeat side thread,
  non-fsync heartbeat writes and a host-stall guard, but deployment parity was
  not checked during this investigation.
- Follow up with execution logs and host metrics to establish the cause, and
  record sustained worker freshness and paper ledger reconciliation. The
  immediate health and dashboard checks confirm resumed paper trading, not
  those longer-term checks.

## Source index

- `README.md`, `OPERATIONS.md` (Services, HALT), `TROUBLESHOOTING.md`
- `src/polymarket_bot/runtime/{heartbeat,watchdog,supervisor,interlock,bus}.py`
- `scripts/reset_halt.sh`
- `deploy/polymarket-bot-supervisor.service`
- Droplet-only evidence viewed: `data/runtime/HALT.json` and a narrow systemd
  supervisor journal excerpt. Evidence still pending: `data/runtime/events.jsonl`,
  `data/runtime/execution.log`, DigitalOcean host metrics and paper ledger
  reconciliation. Runtime data are deliberately excluded from Git.

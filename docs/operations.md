# Operations Guide

## 1) Purpose

This service supports three workflows:
- `trade`: live loop for paper/live IBKR execution.
- `update-universe`: on-demand refresh of tradable symbols.
- `schedule-universe-refresh`: daily ET scheduler for universe refresh.
- `backtest`: dry-run simulation on IBKR historical 5m bars.

## 2) Universe Refresh Modes

### Standard refresh
Command:
```bash
python -m rans.main update-universe
```
Behavior:
- Fetches S&P500 and NASDAQ symbols.
- Merges and rewrites the universe file.
- Prints counts and top-level diff summary.

### Incremental refresh
Command:
```bash
python -m rans.main update-universe --incremental
```
Behavior:
- Fetches and compares against existing `config/universe_symbols.txt`.
- Writes file only if symbols changed.
- Reports `added`, `removed`, and change status.

Use incremental mode in automation pipelines to avoid unnecessary commits/deploys.

## 3) Daily Scheduler

Command:
```bash
python -m rans.main schedule-universe-refresh --incremental
```

Config from `.env`:
- `UNIVERSE_REFRESH_HOUR` (ET hour)
- `UNIVERSE_REFRESH_MINUTE` (ET minute)
- `UNIVERSE_SCHEDULER_POLL_SECONDS`
- `UNIVERSE_SCHEDULER_STATE_FILE`

Scheduler guarantees:
- Runs at or after configured ET time.
- Runs at most once per day (state file tracked by date).
- Safe restarts: state persists in `runtime/universe_scheduler_state.json`.

## 4) Backtest Expectations

Backtest is a realism-focused dry run, not a tick-level simulator.

Rules applied:
- Signal and filters are identical to strategy rules.
- Entry is next 5m candle open.
- Exit precedence per candle: `SL` then `TP` then `3:45 PM ET` time exit.
- Risk model uses:
  - fixed dollars when `RISK_PER_TRADE_DOLLARS` (or backtest `--risk-dollars`) is set
  - otherwise account net liquidation and `RISK_PER_TRADE_PCT`.
- Portfolio cap (`MAX_OPEN_POSITIONS`) is enforced on overlapping simulated trades.
- Backtest market-data caching can reduce rerun time across strategy/parameter sweeps:
  - `BACKTEST_MARKET_DATA_CACHE_ENABLED`
  - `BACKTEST_MARKET_DATA_CACHE_TTL_SECONDS`
  - `BACKTEST_MARKET_DATA_CACHE_DIR`
- Optional 5m BUY gate:
  - daily regime: `SMA20 > SMA200`
  - intraday trigger candle: bullish and close just above intraday `SMA20`
  - knobs: `USE_INTRADAY_BULL_ABOVE_SMA20_FILTER`, `INTRADAY_BULL_ABOVE_SMA20_MAX_DIST_PCT`

## 5) Quant Analytics

Terminal report:
```bash
python -m rans.main quant-report --run-id 12 --source final --min-trades 5 --top 20
```

Compare runs:
```bash
python -m rans.main quant-report --source final --compare-run-ids "10,11,12,13"
```

Exports:
```bash
python -m rans.main quant-report --run-id 12 --source final \
  --export-csv runtime/quant_run12.csv \
  --export-json runtime/quant_run12.json
```

Dashboard:
- Filter source: `auto`, `final`, or `candidate`
- Quant exports by current filter:
  - `GET /export/quant.json`
  - `GET /export/quant.csv`
- Backtest data management in UI:
  - delete a full run
  - delete specific strategy rows within a run (`final`, `candidate`, or `both`)

## 6) systemd Service Management

The trading engine runs as a systemd service (`rans.service`) for automatic restart on crash.

### Install

```bash
# Copy unit files
sudo cp deploy/rans.service      /etc/systemd/system/rans.service
sudo cp deploy/rans-alert@.service /etc/systemd/system/rans-alert@.service
sudo systemctl daemon-reload

# Install logrotate
sudo cp deploy/rans.logrotate /etc/logrotate.d/rans2025

# Enable auto-start on boot and start now
sudo systemctl enable --now rans.service
```

### Day-to-day commands

```bash
sudo systemctl start   rans       # Start the engine
sudo systemctl stop    rans       # Graceful stop (SIGTERM → clean exit)
sudo systemctl restart rans       # Stop + start
sudo systemctl status  rans       # Show last 10 log lines + state
```

### Logs

```bash
journalctl -u rans -f             # Follow live output
journalctl -u rans --since today  # Today's full log
journalctl -u rans -n 100         # Last 100 lines
journalctl -u rans --since "15:00" --until "16:00"  # Time-bounded slice
```

### Restart policy

| Scenario | Behaviour |
|---|---|
| Crash / OOM kill | Restart after 15 s |
| Graceful stop (`systemctl stop`) | No restart |
| 5 crashes within 5 minutes | Engine stops; Telegram alert sent via `rans-alert@.service` |
| Manual operator reset after permanent failure | `sudo systemctl reset-failed rans && sudo systemctl start rans` |

### Emergency: engine stuck after limit breach

```bash
sudo systemctl reset-failed rans   # Clear failure counter
sudo systemctl start rans          # Restart manually
```

**Before restarting after a crash:** verify open positions in TWS and check
`runtime/live/state.json` to confirm RANS state matches actual IBKR positions.

## 7) VM Scheduling (Shut Down After Market, Start Before Open)

Shutting down the VM after market hours saves GCP compute costs and eliminates the need
to handle TWS's nightly auto-restart window — RANS is simply not running.

### Recommended daily schedule (US Eastern)

| Time (ET) | Action |
|---|---|
| ~08:00 AM | VM starts (GCP scheduled start) |
| ~08:00 AM | systemd starts `rans.service` automatically |
| 08:00–08:05 AM | RANS retries connecting to TWS with exponential backoff |
| ~08:05 AM | TWS data farms ready → RANS connects, begins session |
| 04:30 PM | Force-exit fires at 3:55 PM ET; session ends |
| ~05:00 PM | VM stops (GCP scheduled stop) |

### GCP Compute scheduled start/stop

```bash
# Create start schedule (8:00 AM ET = 13:00 UTC, Mon–Fri)
gcloud compute instances add-resource-policies INSTANCE_NAME \
  --resource-policies=rans-start-policy \
  --zone=ZONE

# Or use instance schedules (GA as of 2024):
gcloud compute resource-policies create instance-schedule rans-schedule \
  --region=REGION \
  --vm-start-schedule="0 13 * * 1-5" \
  --vm-stop-schedule="0 21 * * 1-5" \
  --timezone="America/New_York"

gcloud compute instances add-resource-policies INSTANCE_NAME \
  --resource-policies=rans-schedule \
  --zone=ZONE
```

### TWS startup window — reconnect backoff

When the VM starts, RANS launches immediately via systemd but TWS/IB Gateway
takes 3–5 minutes to fully load data farms. RANS handles this automatically:

- **Attempt 1**: immediate
- **Attempt 2**: wait 3s (2¹ × 1.5s)
- **Attempt 3**: wait 6s
- **…** doubling each time, capped at `IB_RECONNECT_MAX_WAIT_SECONDS` (default 120s)
- **First failure**: logged at WARNING; subsequent at DEBUG (no log spam)
- **On success**: failure counter resets, normal operation resumes

Tune if needed via `.env`:
```
IB_RECONNECT_MAX_WAIT_SECONDS=60   # shorter if TWS is fast to start
```

## 8) Production Runbook

Daily sequence:
1. Run scheduler continuously (or trigger on cron).
2. Start `trade` process after IB Gateway/TWS paper is connected.
3. Monitor logs and Telegram for order/exit events.
4. Run end-of-day reconciliation of open positions vs state.

Incident handling:
- If IBKR disconnects: restart process after gateway is healthy.
- If universe update fails: keep last valid universe file; retry later.
- If Telegram fails: logs still contain event trail.

## 7) Cloud Migration Path

Recommended container split:
- Service A: trading loop (`trade`) with strict restart policy.
- Service B: scheduler (`schedule-universe-refresh --incremental`).
- Optional service C: periodic backtest/report generator.

Recommended storage:
- Replace local `runtime/*.json` with Redis/Postgres in cloud.
- Store `.env` values in secret manager.

## 9) Running Locally (Fallback When GCP VM Is Down)

Use this when the GCP VM is unavailable or has connectivity issues with IB Gateway.

**Prerequisites**
- IB Gateway running locally on port 4002 (paper trading)
- `.env` in repo root with the following set:
  ```
  IB_PORT=4002
  STRATEGY_NAME=all
  LIVE_NODE_NAME=local
  LIVE_SYMBOLS_FILE=config/universe_symbols_spy20.txt
  LIVE_TRADE_DB_PATH=runtime/live/live_trades.db
  LIVE_STATE_FILE=runtime/live/state.json
  LIVE_ACTIVE_NODE_STATE_FILE=runtime/live/active_node.json
  LIVE_CONSTRAINTS_FILE=config/TRADING_CONSTRAINTS.md
  ALERT_FALLBACK_FILE=runtime/alerts_fallback.log
  ```

**Morning startup (9:00 AM ET)**

```bash
# 1. Confirm Gateway is healthy
python scripts/test_ibkr_local.py --port 4002

# 2. Run readiness check — all P0 checks must pass
python -m rans.main readiness-check

# 3. Start the engine — will wait and begin scanning at 9:30 AM
mkdir -p runtime/live
python -m rans.main trade
```

**Monitor**
```bash
# In a second terminal
python -m rans.main trade 2>&1 | grep -E "Scan heartbeat|Signal|BUY|SELL|gate"
```

## 8) Observability Checklist

Track at minimum:
- Universe refresh timestamp and changed counts.
- Symbols scanned per 5m cycle.
- Signal count and order placement success/failure.
- Force exits executed at 3:45 PM ET.
- End-of-day open positions = 0 for managed symbols.

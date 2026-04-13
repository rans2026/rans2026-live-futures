# Production Gaps: Implementation Plan

Gaps identified to deploy RANS2025 as a full-fledged live trading system.
Each item is self-contained and ordered by priority. Work top-to-bottom.

**Status legend:** `[ ]` todo · `[~]` in progress · `[x]` done

---

## P0 — Must Fix Before First Real Trade

### G-01: IBKR Pacing Violations Will Kill Live Scans
**Status:** `[x]`

**Problem:**  
`runner.py:484` scans up to 500 symbols per 15m bar, each calling `reqHistoricalData`.
IBKR enforces a hard limit: identical requests (same contract, bar size, date range) trigger pacing
after 6 calls in 2 minutes. A full universe scan will be throttled and eventually disconnected.

**Files to change:**
- `src/rans/adapters/ibkr.py` — add a token-bucket / sleep-based rate limiter
- `src/rans/engine/runner.py` — pass pacing config into broker, or spread scan over time

**Implementation:**
1. Add a `_pacing_delay_seconds: float` field to `IbkrBroker` (default `0.4`).
2. After every `reqHistoricalData` call in `_request_historical_data`, call `self.ib.sleep(self._pacing_delay_seconds)`.
3. Add a rolling counter: if >50 requests in 10 minutes, raise delay to 1.5s automatically.
4. Expose `IB_PACING_DELAY_SECONDS` env var in `config.py`.

**Acceptance criteria:**
- Live scan of 500 symbols completes without a pacing violation error in TWS logs.
- `reqHistoricalData` calls are spaced >= 0.4s apart.

---

### G-02: Bracket Orders Not Cancelled Before Force Exit
**Status:** `[x]`

**Problem:**  
`runner.py:892` `_force_exit_all()` calls `close_position_market(symbol)` without cancelling the
live SL/TP bracket legs first. After the market close fills, orphaned bracket orders remain in IBKR
and can trigger after-hours or on the next open, creating unintended positions.

**Files to change:**
- `src/rans/adapters/ibkr.py` — add `cancel_all_orders_for_symbol(symbol)`
- `src/rans/engine/runner.py` — call cancel before close in `_force_exit_all`

**Implementation:**
1. Add method to `IbkrBroker`:
   ```python
   def cancel_all_orders_for_symbol(self, symbol: str) -> int:
       """Cancel all open orders for the symbol. Returns count cancelled."""
       cancelled = 0
       for trade in self.ib.openTrades():
           if trade.contract.symbol == symbol:
               self.ib.cancelOrder(trade.order)
               cancelled += 1
       self.ib.sleep(0.5)  # let cancels propagate
       return cancelled
   ```
2. In `_force_exit_all`, cancel before close:
   ```python
   self.broker.cancel_all_orders_for_symbol(symbol)
   self.broker.close_position_market(symbol)
   ```
3. Add same cancel step to `Broker` abstract interface.

**Acceptance criteria:**
- After force exit, `list_open_orders()` returns zero orders for any exited symbol.
- No bracket leg triggers after 3:55 PM ET on paper account.

---

### G-03: No Daily Loss Circuit Breaker
**Status:** `[x]`

**Problem:**  
No mechanism stops trading after a configured daily loss threshold. If 10 positions hit stop-loss
in a morning session, the system keeps scanning and placing new trades.

**Files to change:**
- `src/rans/engine/runner.py` — add daily loss check in `_tick` and `_scan_for_signals`
- `src/rans/persistence/live_db.py` — add `session_realized_pnl(session_day)` query
- `src/rans/config.py` — add `MAX_DAILY_LOSS_DOLLARS` and `MAX_DAILY_LOSS_PCT` settings

**Implementation:**
1. Add to `config.py`:
   ```python
   max_daily_loss_dollars: float | None = None
   max_daily_loss_pct: float | None = None   # e.g. 0.02 = 2% of equity
   ```
2. Add `session_realized_pnl(session_day: datetime) -> float` to `LiveTradeDb`
   by joining entry fills (BOT) to exit fills (SLD/SOLD) by order_ref.
3. In `_scan_for_signals`, before scanning:
   ```python
   if self._daily_loss_limit_breached(now):
       logger.warning("Daily loss limit reached — halting new entries")
       self.notifier.alert("CIRCUIT BREAKER: Daily loss limit reached. No new entries today.")
       return
   ```
4. Log the breach once per session day, not every tick.

**Acceptance criteria:**
- When simulated fills push session P&L below threshold, `_scan_for_signals` logs the halt and sends Telegram alert.
- System resumes scanning the next trading day.

---

### G-04: PDT Rule Not Tracked
**Status:** `[ ]`

**Problem:**  
For accounts with net liquidation < $25,000, IBKR enforces the Pattern Day Trader rule:
max 3 round-trip day trades in a rolling 5 business day window. A 4th round-trip will trigger
a margin call and 90-day restriction. RANS has no awareness of this rule.

**Files to change:**
- `src/rans/persistence/live_db.py` — add `count_day_trades_in_window()` query
- `src/rans/engine/runner.py` — add PDT gate before order placement
- `src/rans/config.py` — add `PDT_RULE_ENABLED`, `PDT_MAX_DAY_TRADES`

**Implementation:**
1. Add to `config.py`:
   ```python
   pdt_rule_enabled: bool = True
   pdt_max_day_trades: int = 3
   pdt_lookback_days: int = 5
   ```
2. A day trade = entry fill and exit fill on the same calendar day for the same symbol.
   Add `count_same_day_roundtrips(window_start, window_end)` to `LiveTradeDb`.
3. In `_execute_pending_entries`, before placing:
   ```python
   if self.settings.pdt_rule_enabled:
       day_trades = self.live_db.count_same_day_roundtrips(...)
       if day_trades >= self.settings.pdt_max_day_trades:
           self.notifier.alert("PDT limit reached — skipping entry to protect account")
           del self.state.pending[key]
           continue
   ```
4. Disable with `PDT_RULE_ENABLED=false` for margin/futures accounts.

**Acceptance criteria:**
- System refuses to place a 4th day trade in a 5-day window when PDT is enabled.
- Alert fires with PDT warning before skipping the trade.

---

### G-05: `order_ref` Not Saved in Live DB
**Status:** `[x]`

**Problem:**  
`runner.py:775` calls `record_order_placement(..., order_ref="")`. The actual `order_ref` built
inside `place_entry_with_brackets` is never returned or stored. Without it, fills in the
`live_fills` table cannot be traced back to the RANS signal that caused them.

**Files to change:**
- `src/rans/adapters/ibkr.py` — return `(order_id, order_ref)` from `place_entry_with_brackets`
- `src/rans/core/interfaces.py` — update `Broker` abstract method signature
- `src/rans/engine/runner.py` — unpack and save the returned `order_ref`
- `src/rans/adapters/offline_backtest.py` — update stub to match new signature

**Implementation:**
1. Change `place_entry_with_brackets` return type to `tuple[str, str]` → `(order_id, order_ref)`.
2. In `runner.py`:
   ```python
   order_id, order_ref = self.broker.place_entry_with_brackets(intent)
   ...
   self.live_db.record_order_placement(..., order_ref=order_ref, ...)
   ```
3. Update `Broker` ABC and offline stub accordingly.

**Acceptance criteria:**
- Every row in `live_orders` has a non-empty `order_ref` matching the RANS tag format.
- Fills in `live_fills` can be joined to `live_orders` via `order_ref`.

---

### G-06: State File Has No Atomic Write Protection
**Status:** `[x]`

**Problem:**  
`JsonStateStore.save()` writes directly to `runtime/live/state.json`. A crash or OOM kill
mid-write produces a truncated/corrupted JSON file. On the next restart, `load()` fails and
all pending/managed state is lost, leaving positions untracked.

**Files to change:**
- `src/rans/engine/state.py`

**Implementation:**
1. In `save()`, write to a temp file first then atomically rename:
   ```python
   import tempfile, os
   tmp = Path(str(self.path) + ".tmp")
   tmp.write_text(json.dumps(payload, default=str), encoding="utf-8")
   os.replace(tmp, self.path)   # atomic on POSIX; best-effort on Windows
   ```
2. In `load()`, if main file is corrupt, fall back to `.bak` copy and log a warning.
3. After every successful `save()`, copy the file to `state.json.bak`.

**Acceptance criteria:**
- Simulate a mid-write kill (`kill -9`) — next startup recovers from `.bak` without data loss.
- No JSON parse error on restart after crash.

---

### G-07: No Buying Power Pre-Check Before Order Placement
**Status:** `[x]`

**Problem:**  
`runner.py:709` fetches equity for sizing but does not check if available buying power covers the
intended order. IBKR rejects underfunded orders silently from RANS's perspective. The signal key
gets moved to `managed_keys` and the position is never actually open — RANS thinks it's managing
a ghost position.

**Files to change:**
- `src/rans/adapters/ibkr.py` — add `buying_power() -> float` method
- `src/rans/core/interfaces.py` — add to `Broker` ABC
- `src/rans/engine/runner.py` — add buying power gate before placement

**Implementation:**
1. Add to `IbkrBroker`:
   ```python
   def buying_power(self) -> float:
       self._ensure_connected()
       for row in self.ib.accountValues():
           if row.tag in ("BuyingPower", "AvailableFunds") and row.currency == "USD":
               return float(row.value)
       raise RuntimeError("BuyingPower not found in account values")
   ```
2. In `_execute_pending_entries`, after computing `qty`:
   ```python
   required = qty * pending.entry_price
   if self.broker.buying_power() < required * 1.05:   # 5% buffer
       self.notifier.alert(f"Skipped {symbol}: insufficient buying power")
       del self.state.pending[key]
       continue
   ```

**Acceptance criteria:**
- When account is near full, signal is skipped with a clear log and Telegram alert.
- `managed_keys` never contains a symbol for which no IBKR order was actually placed.

---

## P1 — High Priority (Within First Week Live)

### G-08: No Realized P&L Tracking Per Trade
**Status:** `[x]`

**Problem:**  
Fills are stored in `live_fills` but no code matches entry fills to exit fills to compute per-trade
realized P&L. The dashboard shows open positions but not how much has been made or lost today.

**Files to change:**
- `src/rans/persistence/live_db.py` — add `compute_session_pnl(session_day)` and `trade_summary()`
- `src/rans/dashboard/service.py` — expose P&L in dashboard data
- `src/rans/dashboard/app.py` — add `/api/pnl/today` endpoint

**Implementation:**
1. In `LiveTradeDb`, add a view or query that pairs `BOT` fills with `SLD` fills by `order_ref`:
   - Entry fill: side = BOT, linked via `order_ref`
   - Exit fill: side = SLD, same `order_ref`
   - P&L per trade = `(exit_price - entry_price) * shares` for longs
2. `session_realized_pnl(session_day)` sums completed round-trips for the day.
3. Add to dashboard: session P&L, win count, loss count, largest win, largest loss.

**Acceptance criteria:**
- After a paper trade closes, `/api/pnl/today` returns non-zero realized P&L.
- Matches TWS "Account" → "P&L" within ±$1 rounding.

---

### G-09: Force Exit Does Not Verify Closure
**Status:** `[x]`

**Problem:**  
`_force_exit_all()` fires market orders and clears `managed_keys` immediately. There is no
re-check that positions actually closed. During fast markets or if TWS is lagging, market orders
can queue. The position remains open, unmanaged, overnight.

**Files to change:**
- `src/rans/engine/runner.py` — add post-exit verification loop

**Implementation:**
1. After placing all force-exit orders, wait 10 seconds then re-query positions:
   ```python
   self.ib.sleep(10)
   still_open = {p.symbol for p in self.broker.open_positions() if p.quantity > 0}
   for symbol in still_open & managed_symbols:
       self.notifier.alert(f"ALERT: Force-exit for {symbol} may not have filled. Check TWS.")
       logger.error("Force-exit unconfirmed for %s", symbol)
   ```
2. Send Telegram alert for any unconfirmed closures so the operator can intervene manually.

**Acceptance criteria:**
- Unconfirmed position after force-exit triggers a Telegram alert with the symbol name.

---

### G-10: IBKR Error Events Not Monitored
**Status:** `[x]`

**Problem:**  
`ib_insync` emits error events (code 1100 = disconnected, 1102 = reconnected, 162 = historical
data pacing, 200 = no security definition) via `ib.errorEvent`. None are subscribed to.
A silent data farm disconnect causes `fetch_recent_candles` to return stale cache, generating
false signals on stale data.

**Files to change:**
- `src/rans/adapters/ibkr.py` — subscribe to `ib.errorEvent` in `__init__` or `_ensure_connected`

**Implementation:**
1. In `IbkrBroker.__init__`:
   ```python
   self.ib.errorEvent += self._on_ib_error
   self._data_farm_ok: bool = True
   ```
2. Add handler:
   ```python
   def _on_ib_error(self, reqId, errorCode, errorString, contract):
       if errorCode in (1100, 2110):  # disconnected
           logger.error("IB disconnect: %d %s", errorCode, errorString)
           self._data_farm_ok = False
       elif errorCode in (1101, 1102):  # reconnected
           logger.info("IB reconnected: %d %s", errorCode, errorString)
           self._data_farm_ok = True
       elif errorCode == 162:  # pacing violation
           logger.warning("IB pacing violation: %s", errorString)
       elif errorCode not in (2104, 2106, 2158):  # suppress normal info codes
           logger.warning("IB error %d: %s", errorCode, errorString)
   ```
3. Guard `fetch_recent_candles` and `fetch_daily_candles` with a `_data_farm_ok` check.

**Acceptance criteria:**
- TWS disconnect logs at ERROR level and pauses candle fetches.
- Reconnect resumes fetches without restart.

---

### G-11: No Process Supervision / Auto-Restart
**Status:** `[x]`

**Problem:**  
The system runs as a bare Python process. An OOM kill, unhandled exception at startup, or OS
signal leaves all positions open with no management until manual restart.

**Files to change:**
- `deploy/rans.service` — new systemd unit file
- `docs/operations.md` — add service management commands

**Implementation:**
1. Create `deploy/rans.service`:
   ```ini
   [Unit]
   Description=RANS2025 Live Trading Engine
   After=network.target

   [Service]
   Type=simple
   User=rans
   WorkingDirectory=/opt/rans2025
   EnvironmentFile=/opt/rans2025/.env
   ExecStart=/opt/rans2025/.venv/bin/python -m rans.main trade
   Restart=on-failure
   RestartSec=15s
   StartLimitIntervalSec=300
   StartLimitBurst=5
   StandardOutput=journal
   StandardError=journal

   [Install]
   WantedBy=multi-user.target
   ```
2. Add logrotate config: `deploy/rans.logrotate`.
3. Document in `ops.md`: `systemctl start/stop/status rans`.

**Acceptance criteria:**
- After `kill -9 <pid>`, systemd restarts the process within 15 seconds.
- After 5 restarts in 5 minutes, systemd stops trying and sends a failure alert.

---

### G-12: No Secrets Management
**Status:** `[x]`

**Problem:**  
Live credentials (Telegram tokens, IBKR account info) live in `.env` as plaintext. The Terraform
infra already has GCP infrastructure set up.

**Files to change:**
- `deploy/start.sh` — fetch secrets at startup from GCP Secret Manager
- `docs/operations.md` — document secret rotation procedure

**Implementation:**
1. Store secrets in GCP Secret Manager:
   - `rans/telegram-bot-token`
   - `rans/ib-client-id`
2. In startup script, inject into environment before launching:
   ```bash
   export TELEGRAM_BOT_TOKEN=$(gcloud secrets versions access latest --secret=rans-telegram-bot-token)
   exec python -m rans.main trade
   ```
3. Remove secrets from `.env.example`; replace with `# fetched from GCP Secret Manager`.

**Acceptance criteria:**
- `.env` file contains no live credentials.
- Process starts successfully after `gcloud auth application-default login`.

---

## P2 — Important (Before Scaling Capital)

### G-13: Multi-Strategy Symbol Overlap (Double Position Risk)
**Status:** `[x]`

**Problem:**  
Two strategies can queue pending entries for the same symbol between scan and execution.
Gate [8] only blocks if the symbol is already in an open IBKR position. Two pending entries
for AAPL from different strategies both pass gate [8] at scan time and both execute.

**Files to change:**
- `src/rans/engine/runner.py` — extend symbol overlap check to include `state.pending`

**Implementation:**
1. In `_scan_for_signals`, when checking symbol overlap, include pending entries:
   ```python
   pending_symbols = {v.symbol for v in self.state.pending.values()}
   combined_open = open_symbols | pending_symbols
   ```
2. Pass `combined_open` into `_passes_signal_flow_constraints` as `open_symbols`.
3. Add a log line when a signal is dropped due to pending-symbol collision.

**Acceptance criteria:**
- When strategy A queues AAPL, strategy B's AAPL signal is dropped at gate [8].
- Only one AAPL position ever appears in IBKR at a time.

---

### G-14: No Earnings Event Filter
**Status:** `[ ]`

**Problem:**  
No check for scheduled earnings before entering a position. Entering a technical trade 1-2 hours
before an earnings release is a known pattern that bypasses the strategy's edge entirely.

**Files to change:**
- `src/rans/utils/earnings_calendar.py` — new file, fetch from Yahoo Finance or similar free API
- `src/rans/engine/runner.py` — add earnings gate in `_passes_signal_flow_constraints`
- `src/rans/config.py` — add `EARNINGS_FILTER_ENABLED`, `EARNINGS_BLOCK_HOURS_BEFORE`

**Implementation:**
1. At start of each session day, fetch earnings calendar for the current date.
   `yfinance` provides `Ticker.calendar` with earnings dates.
2. Cache the result in memory for the session (re-fetch after midnight).
3. In `_passes_signal_flow_constraints`, add gate [10.5]:
   ```python
   if self._is_earnings_day(symbol, now):
       logger.info("Signal gate [10.5] DROP %s: earnings today", symbol)
       return False
   ```
4. Config: `EARNINGS_FILTER_ENABLED=true`, `EARNINGS_BLOCK_HOURS_BEFORE=2`.

**Acceptance criteria:**
- A symbol with earnings today is dropped at the gate and logged.
- Calendar is cached; no repeated API calls per tick.

---

### G-15: No Health Check Endpoint
**Status:** `[x]`

**Problem:**  
The FastAPI dashboard has no `/health` route. External uptime monitoring (Grafana, GCP uptime
checks) cannot verify the system is alive and connected to IBKR.

**Files to change:**
- `src/rans/dashboard/app.py`

**Implementation:**
1. Add endpoint:
   ```python
   @app.get("/health")
   def health():
       return {
           "status": "ok",
           "ibkr_connected": broker.ib.isConnected(),
           "pending_entries": len(state.pending),
           "managed_positions": len(state.managed_keys),
           "timestamp": datetime.now(tz).isoformat(),
       }
   ```
2. Return HTTP 503 if `ibkr_connected` is False.
3. Add to Grafana synthetic monitor or GCP uptime check targeting `/health`.

**Acceptance criteria:**
- `GET /health` returns 200 with IBKR connected, 503 when disconnected.
- Uptime monitor alerts within 2 minutes of disconnection.

---

### G-16: Single Telegram Notification Channel (No Fallback)
**Status:** `[x]`

**Problem:**  
If the Telegram API is unreachable or the bot token expires, zero alerts are sent.
Critical events (circuit breaker, force-exit failure, order placement error) go unnoticed.

**Files to change:**
- `src/rans/adapters/telegram.py` — add fallback to local file-based alert log
- `src/rans/config.py` — add `ALERT_FALLBACK_FILE` path

**Implementation:**
1. Wrap `TelegramNotifier.alert()` in try/except.
2. On failure, append the alert text to `runtime/alerts_fallback.log` with timestamp.
3. Optionally add a second notifier: email via SMTP or a webhook.
4. At startup, send a test ping and warn if Telegram is unreachable.

**Acceptance criteria:**
- When Telegram is unreachable, alerts appear in `runtime/alerts_fallback.log`.
- No alert is silently dropped.

---

### G-17: No Slippage / Fill Quality Tracking
**Status:** `[x]`

**Problem:**  
System plans entry at `signal.entry_price` but places a market order. Actual fill price differs.
No comparison is made. Over time, slippage erodes P&L vs backtest expectations — but there's
no data to measure it.

**Files to change:**
- `src/rans/persistence/live_db.py` — store `planned_entry` alongside `actual_fill_price`
- `src/rans/dashboard/service.py` — add slippage metrics to analytics

**Implementation:**
1. `live_orders.planned_entry` already exists. When matching to the entry fill in `live_fills`,
   compute: `slippage = actual_fill_price - planned_entry` (for longs).
2. Add `avg_slippage_cents` and `total_slippage_dollars` to the daily stats.
3. Alert if average session slippage exceeds a configurable threshold.

**Acceptance criteria:**
- Dashboard shows average slippage per strategy.
- Slippage data is queryable from `live_db` for backtesting calibration.

---

## P3 — Operational Hardening

### G-18: TWS Auto-Restart Window Not Handled
**Status:** `[x]`

**Problem:**  
TWS has a configurable nightly auto-restart (typically 11:45 PM ET). During that window,
the RANS connection drops. `_ensure_connected()` retries immediately and fails repeatedly,
flooding logs. After TWS comes back, reconnection works but the retry loop wastes time.

**Files to change:**
- `src/rans/adapters/ibkr.py` — add exponential backoff with jitter to `_ensure_connected`
- `src/rans/config.py` — add `IB_RECONNECT_MAX_WAIT_SECONDS`

**Implementation:**
1. Track `_reconnect_failures: int = 0` on the broker.
2. In `_ensure_connected`, on failure: `sleep(min(2 ** failures * 1.5, max_wait))`.
3. On success, reset `_reconnect_failures = 0`.
4. Log first failure at WARN, subsequent at DEBUG to avoid log spam.

**Acceptance criteria:**
- After TWS restart, RANS reconnects within 2 minutes without log flooding.
- No order is placed during the reconnect window.

---

### G-19: No Pre-Market Readiness Check
**Status:** `[x]`

**Problem:**  
No automated startup validation at 9:00 AM ET. If the constraints file is malformed, IBKR is
disconnected, or the state file is corrupt, the system silently starts in a degraded mode
(all signals dropped at gate [0]) without alerting the operator.

**Files to change:**
- `src/rans/main.py` — add `readiness-check` CLI command
- `src/rans/engine/runner.py` — call readiness check at startup

**Implementation:**
1. Add CLI command `python -m rans.main readiness-check` that verifies:
   - IBKR connection reachable
   - Constraints file valid and parseable
   - State file readable (or absent — acceptable)
   - At least one strategy is ACTIVE in constraints
   - Telegram sends test ping successfully
2. Print pass/fail for each check with actionable error messages.
3. Call automatically at startup; abort if any P0 check fails.

**Acceptance criteria:**
- `readiness-check` exits 0 when all checks pass, 1 otherwise.
- Startup is blocked until IBKR is connected and constraints are valid.

---

### G-20: No Post-Session Reconciliation Report
**Status:** `[x]`

**Problem:**  
No end-of-day summary comparing RANS trade records against what actually happened in IBKR.
Any discrepancy (missed fill, wrong quantity, orphaned bracket order) is only caught by
manually inspecting TWS account history.

**Files to change:**
- `src/rans/engine/runner.py` — add `_post_session_report()` called after force exit
- `src/rans/persistence/live_db.py` — add session summary query

**Implementation:**
1. At 4:00 PM ET (post force-exit), generate and send a Telegram summary:
   ```
   Session Summary - 2026-04-07
   Trades placed: 8
   Fills confirmed: 8
   Realized P&L: +$342.10
   Open positions: 0
   Unconfirmed orders: 0
   Slippage avg: -$0.04/share
   ```
2. If any `managed_keys` remain non-empty after market close, flag as unresolved.

**Acceptance criteria:**
- Telegram receives a session summary within 5 minutes of market close every trading day.
- Unresolved positions are flagged as ALERT in the summary.

---

### G-21: No Startup Fill Reconciliation After Disconnect
**Status:** `[x]`

**Problem:**
`list_executions()` calls `reqExecutions()` with no filter, which only returns fills from
the **current TWS session**. After a VM restart or overnight shutdown, yesterday's fills
are not in the current session. Specifically:

- SL/TP bracket legs that fired while RANS was disconnected may not be synced
- TWS EOD auto-liquidation fills (market orders generated by TWS, not RANS) are missed
- `managed_keys` gets cleaned by `_close_orphaned_managed_positions()` (position is flat),
  but the exit fill is never written to `live_fills` → P&L tracking has a gap

**Files to change:**
- `src/rans/adapters/ibkr.py` — add `list_executions_since(since_dt)` using `ExecutionFilter`
- `src/rans/core/interfaces.py` — add to `Broker` ABC
- `src/rans/adapters/offline_backtest.py` — stub
- `src/rans/engine/runner.py` — add `_startup_fill_reconciliation()` called at `run_forever()` start
- `src/rans/config.py` — add `live_fill_lookback_days`

**Implementation:**
1. Add to config:
   ```python
   live_fill_lookback_days: int = 2  # how many days back to backfill at startup
   ```
2. Add to `IbkrBroker`:
   ```python
   def list_executions_since(self, since_dt: datetime) -> list[dict]:
       from ib_insync import ExecutionFilter
       self._ensure_connected()
       since_str = since_dt.strftime("%Y%m%d %H:%M:%S")
       fills = self.ib.reqExecutions(ExecutionFilter(time=since_str))
       ...  # same parsing as list_executions
   ```
3. In `runner.run_forever()`, before the main loop:
   ```python
   self._startup_fill_reconciliation()
   ```
4. `_startup_fill_reconciliation()` fetches fills since `now - timedelta(days=settings.live_fill_lookback_days)`,
   inserts via `live_db.insert_fills()` (idempotent due to `INSERT OR IGNORE`), and logs count.

**Acceptance criteria:**
- After a VM restart, `live_fills` contains fills from the previous session's SL/TP exits.
- Fills with no `order_ref` (TWS-generated EOD liquidations) are stored but flagged in logs.
- `session_realized_pnl()` for yesterday returns the correct value after a next-day startup.

---

## Implementation Order

Work the gaps in this exact sequence for maximum safety at each stage:

| # | Gap | Estimated Effort |
|---|-----|-----------------|
| 1 | G-06: Atomic state write | 1 hour |
| 2 | G-05: Save order_ref to DB | 2 hours |
| 3 | G-01: IBKR pacing rate limiter | 2 hours |
| 4 | G-02: Cancel brackets before force exit | 1 hour |
| 5 | G-07: Buying power pre-check | 2 hours |
| 6 | G-10: Subscribe to IBKR error events | 2 hours |
| 7 | G-03: Daily loss circuit breaker | 3 hours |
| 8 | G-04: PDT rule tracking | 3 hours |
| 9 | G-09: Verify force exit closure | 1 hour |
| 10 | G-13: Pending symbol overlap | 1 hour |
| 11 | G-08: Realized P&L tracking | 4 hours |
| 12 | G-11: systemd service file | 1 hour |
| 13 | G-15: Health check endpoint | 1 hour |
| 14 | G-19: Pre-market readiness check | 2 hours |
| 15 | G-14: Earnings event filter | 3 hours |
| 16 | G-17: Slippage tracking | 2 hours |
| 17 | G-16: Telegram fallback log | 1 hour |
| 18 | G-18: TWS reconnect backoff | 1 hour |
| 19 | G-20: Post-session report | 2 hours |
| 20 | G-12: GCP Secret Manager | 2 hours |

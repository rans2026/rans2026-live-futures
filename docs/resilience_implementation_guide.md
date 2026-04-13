# RANS Live Futures — Resilience Implementation Guide

**Purpose:** This document is a self-contained implementation spec for hardening the RANS live futures trading system. It is written so that any capable LLM (or engineer) can pick up any gap and implement it independently, without needing to read the full codebase first.

**Risk tiers:**
- **P0 — Financial harm**: Must fix before any live capital is at risk
- **P1 — Silent failures / data loss**: Can cause wrong state, missed fills, bad orders
- **P2 — Operational hardening**: Degrades gracefully today, but has a sharp edge
- **P3 — Observability/UX**: System works, but blind spots remain

---

## CODEBASE MAP (read before implementing)

```
src/rans/
├── main.py                          CLI entry point (436 lines)
├── adapters/ibkr.py                 IBKR broker (1102 lines)
├── engine/runner.py                 Strategy execution loop (959 lines)
├── engine/readiness.py              Pre-market startup validation
├── persistence/live_db.py           SQLite order/fill tracking (396 lines)
├── live_constraints.py              YAML constraint loader
├── strategies/futures_selected.py  10 futures strategies (535+ lines)
├── adapters/telegram.py             Notifier with fallback (67 lines)
└── live_dashboard/app.py            FastAPI dashboard (1097 lines)

config/TRADING_CONSTRAINTS.md        Strategy whitelists + time gates (live reloadable)
runtime/live/live_trades.db          SQLite (orders, fills, actions)
runtime/live/state.json              Pending/managed position state (atomic write)
runtime/live/state.json.bak          Backup state file
```

**Key shared types** (from `rans_shared`, re-exported through `src/rans/`):
- `TradeIntent`: `symbol, side, entry_price, stop_loss, target, signal_time, strategy, notes`
- `Candle`: `time, open, high, low, close, volume`
- `JsonStateStore`: `.load()`, `.save(state_dict)`, atomic write via `.tmp` + `os.replace()`

**10-step signal gate** (in `runner.py::_passes_signal_flow_constraints()`):
- Gate 0: constraints loaded
- Gate 1: strategy not deleted
- Gate 2: strategy ACTIVE
- Gate 3: time window allowed
- Gate 4: SPY direction match
- Gate 5: stock-vs-EMA direction
- Gate 6: stop loss distance ≥ min
- Gate 7: entry price ≥ min
- Gate 8: symbol not already open
- Gate 9: open position count < max
→ Insert new gates as 10.x, 10.y, etc. to avoid renumbering

---

## P0 — GAP 1: Dashboard "Close Position" Does Not Cancel Bracket Legs

### Problem
The dashboard's manual close action calls `broker.close_position_market(symbol)` but does NOT first cancel the open SL and TP bracket orders. After the position closes, the orphaned bracket legs (especially the stop-loss order) may execute against a new position or get filled in pre/post-market unexpectedly.

### Impact
Orphaned stop-loss order fills the next morning, selling a contract the system doesn't own → naked short. This is a real financial risk.

### File to modify
`src/rans/live_dashboard/app.py` — the `/api/actions/close/{symbol}` endpoint

### Implementation

Find the close-position endpoint (approximately around line 800-900 in `app.py`). It looks like:
```python
@app.post("/api/actions/close/{symbol}")
async def close_position(symbol: str):
    broker.close_position_market(symbol)
    # ... state cleanup
```

Change to:
```python
@app.post("/api/actions/close/{symbol}")
async def close_position(symbol: str):
    # Step 1: Cancel all open bracket legs FIRST to prevent orphaned orders
    try:
        cancel_result = broker.cancel_all_orders_for_symbol(symbol)
        logger.info(f"Dashboard close: cancelled bracket orders for {symbol}: {cancel_result}")
    except Exception as e:
        logger.warning(f"Dashboard close: could not cancel orders for {symbol}: {e}")
        # Continue with market close even if cancellation fails; IBKR will reject fills on flat position

    # Step 2: Close the position with market order
    try:
        broker.close_position_market(symbol)
    except Exception as e:
        logger.error(f"Dashboard close: failed to close position for {symbol}: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    # Step 3: Clean up state
    # ... existing state cleanup code
```

Also verify the `_force_exit_all()` logic in `runner.py` already follows this same cancel-then-close pattern. Confirm `cancel_all_orders_for_symbol()` is called before `close_position_market()` in both code paths.

### Tests to write
File: `tests/test_dashboard_close_cancels_brackets.py`
- `test_close_position_cancels_brackets_first`: mock broker; assert `cancel_all_orders_for_symbol` called BEFORE `close_position_market`
- `test_close_proceeds_if_cancel_fails`: `cancel_all_orders_for_symbol` raises exception; assert `close_position_market` still called
- `test_close_returns_500_if_market_close_fails`: `close_position_market` raises; assert HTTP 500 returned

---

## P1 — GAP 2: Data Farm "Paused" State Can Get Stuck Forever

### Problem
When IBKR sends error code 1100 or 2110 (data farm disconnect), `_data_farm_ok` is set to `False` and all candle fetches are paused. The flag is only reset when codes 1101 or 1102 (reconnect) arrive. If the reconnect event never fires (which can happen after certain TWS restart sequences or brief network hiccups), the system silently scans zero symbols for the entire session.

### Impact
Silent failure: system appears healthy (connected to IBKR, no errors) but generates zero signals. Entire trading session wasted. No alert fired.

### File to modify
`src/rans/adapters/ibkr.py`

### Implementation

**Step 1** — Track when the pause started:
```python
# Add to __init__ or where _data_farm_ok is initialized:
self._data_farm_ok: bool = True
self._data_farm_paused_at: datetime | None = None
DATA_FARM_MAX_PAUSE_SECONDS = 300  # 5 minutes; configurable
```

**Step 2** — Set timestamp when pausing:
```python
# In the error event handler where codes 1100/2110 are handled:
self._data_farm_ok = False
self._data_farm_paused_at = datetime.now(timezone.utc)
logger.error(f"IB disconnect [{code}]: data farm paused at {self._data_farm_paused_at}")
```

**Step 3** — Add a `check_data_farm_health()` method called each tick from `runner.py`:
```python
def check_data_farm_health(self, notifier) -> bool:
    """
    If data farm has been paused for longer than DATA_FARM_MAX_PAUSE_SECONDS,
    attempt to force-reset by disconnecting and reconnecting.
    Returns True if healthy, False if still stuck.
    """
    if self._data_farm_ok:
        return True
    if self._data_farm_paused_at is None:
        return True

    elapsed = (datetime.now(timezone.utc) - self._data_farm_paused_at).total_seconds()
    if elapsed > DATA_FARM_MAX_PAUSE_SECONDS:
        logger.warning(
            f"Data farm paused for {elapsed:.0f}s (>{DATA_FARM_MAX_PAUSE_SECONDS}s). "
            "Attempting force reconnect."
        )
        notifier.alert(
            f"⚠️ IBKR data farm stuck for {elapsed:.0f}s. Forcing reconnect."
        )
        try:
            self._ib.disconnect()
            time.sleep(5)
            self._ensure_connected()
            self._data_farm_ok = True
            self._data_farm_paused_at = None
            logger.info("Force reconnect succeeded; data farm restored.")
            return True
        except Exception as e:
            logger.error(f"Force reconnect failed: {e}")
            return False
    return False  # still paused but within grace period
```

**Step 4** — Call from `runner.py` in `_tick()`, early in the function:
```python
if not broker.check_data_farm_health(notifier):
    logger.warning("Data farm health check failed; skipping scan this tick.")
    return
```

**Step 5** — Fix `fetch_daily_candles()` bypass: in `ibkr.py`, the `fetch_daily_candles()` method (used for daily-level indicators) must also check `_data_farm_ok`:
```python
def fetch_daily_candles(self, symbol: str, ...) -> list[Candle]:
    if not self._data_farm_ok:
        raise RuntimeError(f"Data farm disconnected; cannot fetch daily candles for {symbol}")
    # ... existing implementation
```

### Tests to write
File: `tests/test_data_farm_stuck.py`
- `test_health_ok_when_farm_connected`: `_data_farm_ok=True` → `check_data_farm_health()` returns True, no reconnect
- `test_health_within_grace_period`: paused 60s ago (<300s) → returns False, no reconnect attempt
- `test_force_reconnect_after_timeout`: paused 301s ago → disconnect+reconnect called, alert sent
- `test_alert_sent_on_stuck_farm`: verify `notifier.alert()` called with "stuck" message
- `test_fetch_daily_candles_blocked_when_farm_down`: `_data_farm_ok=False` → raises RuntimeError

---

## P1 — GAP 3: No Atomicity Between Order Placement and DB Record

### Problem
In `runner.py`, the sequence is:
1. `order_id, order_ref = broker.place_entry_with_brackets(intent)`  ← order sent to IBKR
2. `live_db.record_order_placement(order_id, order_ref, ...)`  ← written to DB

If the process crashes or the DB write fails between steps 1 and 2, the order exists in IBKR but has no DB record. On restart, RANS sees the open IBKR position but can't compute P&L, slippage, or session-level stats for it.

### Impact
Orphaned positions: managed by IBKR (SL/TP legs active) but invisible to RANS P&L tracking and session reports. Force-exit still works (uses live IBKR state), but trade never attributed to a strategy.

### Files to modify
`src/rans/engine/runner.py` — order placement block

### Implementation

Wrap the placement + DB write in a compensation pattern:

```python
order_id, order_ref = None, None
try:
    order_id, order_ref = broker.place_entry_with_brackets(intent)
except Exception as e:
    logger.error(f"Order placement failed for {symbol}: {e}")
    live_db.record_rejected_order(symbol, strategy, side, qty, intent, reason=str(e))
    notifier.alert(f"⚠️ Order placement failed: {symbol} {side} — {e}")
    return

# Order is in IBKR — write DB record immediately
try:
    live_db.record_order_placement(order_id, order_ref, symbol, strategy, side, qty, intent)
except Exception as db_err:
    # CRITICAL: order placed but not recorded — log with full context for manual recovery
    logger.critical(
        f"DB record failed after successful order placement! "
        f"order_id={order_id} order_ref={order_ref} symbol={symbol} strategy={strategy} "
        f"side={side} qty={qty} entry={intent.entry_price} sl={intent.stop_loss} "
        f"target={intent.target}. MANUAL RECONCILIATION REQUIRED."
    )
    notifier.alert(
        f"🔴 CRITICAL: Order placed but DB write failed. "
        f"order_ref={order_ref} {symbol} {side}. Check logs for manual recovery."
    )
    # Do NOT return — still add to managed_keys so RANS tracks the position
    # The order will be reconciled on next startup via list_executions()

# Add to managed state regardless of DB write outcome
state.add_managed_key(f"{symbol}:{order_ref}")
state.remove_pending(pending_key)
state.save()
```

### Tests to write
File: `tests/test_order_db_atomicity.py`
- `test_critical_alert_on_db_write_failure`: `live_db.record_order_placement` raises; assert CRITICAL log + alert sent
- `test_managed_key_added_even_if_db_fails`: DB write fails; assert `state.managed_keys` still contains the key
- `test_rejected_order_recorded_on_placement_failure`: `broker.place_entry_with_brackets` raises; assert `live_db.record_rejected_order` called

---

## P1 — GAP 4: No Order Rejection Rate Circuit Breaker

### Problem
If IBKR starts systematically rejecting orders (margin call, wrong contract specs, account restrictions), the system will continue submitting orders on every scan tick. Each rejected order is logged, but no automatic halt fires. The system can submit dozens of failing orders per hour.

### Impact
Dozens of IBKR error events, potential pacing violations, account flags for repeated failed orders.

### Files to modify
`src/rans/engine/runner.py` — add rejection counter
`src/rans/persistence/live_db.py` — add rejection query

### Implementation

**Step 1** — Add a rolling rejection counter to `LiveTradeDb`:
```python
def count_recent_rejections(self, since: datetime) -> int:
    """Count orders rejected since the given timestamp."""
    row = self._conn.execute(
        "SELECT COUNT(*) FROM live_rejected_orders WHERE rejected_time >= :since",
        {"since": since.isoformat()}
    ).fetchone()
    return row[0] if row else 0
```

**Step 2** — Add circuit breaker check in `runner.py` before any order execution:
```python
REJECTION_WINDOW_MINUTES = 30
REJECTION_HALT_THRESHOLD = 5  # halt if 5+ rejections in 30 minutes

def _rejection_circuit_open(self) -> bool:
    window_start = clock.now() - timedelta(minutes=REJECTION_WINDOW_MINUTES)
    recent_rejections = live_db.count_recent_rejections(window_start)
    if recent_rejections >= REJECTION_HALT_THRESHOLD:
        logger.error(
            f"Rejection circuit breaker: {recent_rejections} order rejections "
            f"in last {REJECTION_WINDOW_MINUTES}min. Halting new entries."
        )
        notifier.alert(
            f"🔴 Order rejection circuit breaker fired: {recent_rejections} rejections "
            f"in {REJECTION_WINDOW_MINUTES}min. Investigate account/broker state."
        )
        return True
    return False
```

**Step 3** — Call at the top of `_execute_pending_entries()`:
```python
if self._rejection_circuit_open():
    return
```

### Tests to write
File: `tests/test_rejection_circuit_breaker.py`
- `test_allows_order_below_threshold`: 4 recent rejections → order placed normally
- `test_halts_at_threshold`: 5 recent rejections → order NOT placed, alert sent
- `test_window_is_rolling`: rejections from 31 minutes ago NOT counted
- `test_circuit_resets_after_window`: rejections expire → orders resume

---

## P2 — GAP 5: Telegram Alert Rate Limiting

### Problem
Gate [0] fires when the constraint file is unreadable. If the file is malformed and stays that way for 60 minutes (4 scan ticks/hour × many symbols), Telegram can receive hundreds of duplicate alerts. No rate limiting exists.

### Impact
Telegram bot gets rate-limited by Telegram's API (429 Too Many Requests). All alerts (including critical ones) stop flowing.

### File to modify
`src/rans/adapters/telegram.py`

### Implementation

Add deduplication by message hash + cooldown window to the `TelegramNotifier`:

```python
import hashlib
import time

ALERT_COOLDOWN_SECONDS = 300  # same alert won't repeat within 5 minutes


class TelegramNotifier:
    def __init__(self, ...):
        # ... existing init
        self._alert_last_sent: dict[str, float] = {}  # message_hash -> unix timestamp

    def alert(self, message: str) -> None:
        msg_hash = hashlib.md5(message.encode()).hexdigest()
        now = time.time()
        last_sent = self._alert_last_sent.get(msg_hash, 0)

        if now - last_sent < ALERT_COOLDOWN_SECONDS:
            logger.debug(f"Alert suppressed (cooldown active): {message[:60]}...")
            return

        self._alert_last_sent[msg_hash] = now
        self._send(message)  # existing send implementation

    def _send(self, message: str) -> None:
        # ... move existing send logic here
```

**Note:** P&L alerts and force-exit alerts have dynamic content (dollar amounts change each tick) — they will never hash the same, so they bypass the cooldown naturally. Only repeated identical messages (like "constraints unavailable") get suppressed.

### Tests to write
File: `tests/test_telegram_rate_limiting.py`
- `test_identical_alerts_suppressed_within_cooldown`: send same message twice within 5min → only 1 HTTP call
- `test_identical_alert_resent_after_cooldown`: send same message, wait 5min, send again → 2 HTTP calls
- `test_different_alerts_not_suppressed`: two distinct messages within 5min → both sent
- `test_dynamic_pnl_alerts_always_sent`: messages with different P&L values → each sent

---

## P2 — GAP 6: Slippage Threshold Alert

### Problem
Slippage is tracked and logged per fill, but there is no alert when slippage exceeds an acceptable threshold. If a strategy is suddenly experiencing high slippage (e.g., due to order routing issues or thin markets), the operator has no way to know without reading logs.

### Files to modify
`src/rans/engine/runner.py` — in the fill sync / alert section

### Implementation

After syncing a fill and computing slippage, add threshold check:

```python
SLIPPAGE_FUTURES_TICKS = 2  # alert if > 2 ticks slippage on futures

def _check_and_alert_slippage(self, symbol: str, planned_entry: float,
                               actual_fill: float, qty: int) -> None:
    slippage_per_unit = abs(actual_fill - planned_entry)
    total_slippage = slippage_per_unit * qty

    # Use tick size for futures threshold (use existing tick_size() helper in ibkr.py)
    threshold = SLIPPAGE_FUTURES_TICKS * tick_size(symbol)

    if slippage_per_unit > threshold:
        logger.warning(
            f"High slippage on {symbol}: planned={planned_entry:.4f} "
            f"actual={actual_fill:.4f} slippage={slippage_per_unit:.4f}/unit "
            f"total=${total_slippage:.2f}"
        )
        notifier.alert(
            f"⚠️ High slippage: {symbol} planned={planned_entry:.4f} "
            f"filled={actual_fill:.4f} slippage=${total_slippage:.2f} total"
        )
```

Call `_check_and_alert_slippage()` right after `live_db.insert_fills()` succeeds.

### Tests to write
File: `tests/test_slippage_alert.py`
- `test_no_alert_below_threshold`: 0.25-tick slippage, threshold=2 ticks → no alert
- `test_alert_above_threshold`: 3-tick slippage → alert fired with dollar amount
- `test_alert_uses_futures_tick_size`: MES (tick=0.25) with 3-tick slippage → threshold = 0.50, fires correctly

---

## P2 — GAP 7: Fill Sync Not Batched (Performance)

### Problem
`list_executions()` (fill sync) is called every tick and fetches ALL fills from IBKR since `now - timedelta(days=lookback_days)`. As the session progresses and fill count grows, each call fetches and re-inserts the same fills (idempotent via `INSERT OR IGNORE`). On high-activity days (50+ fills), this becomes wasteful.

### Files to modify
`src/rans/adapters/ibkr.py` — `list_executions()`
`src/rans/persistence/live_db.py` — add latest-fill timestamp query

### Implementation

**Step 1** — Add a query for the most recent fill timestamp:
```python
def latest_fill_time(self) -> datetime | None:
    """Returns exec_time of the most recently recorded fill, or None if no fills."""
    row = self._conn.execute(
        "SELECT MAX(exec_time) FROM live_fills"
    ).fetchone()
    if row and row[0]:
        return datetime.fromisoformat(row[0])
    return None
```

**Step 2** — In `runner.py` tick, pass the latest known fill time to the sync:
```python
since = live_db.latest_fill_time() or (clock.now() - timedelta(days=settings.LIVE_FILL_LOOKBACK_DAYS))
new_fills = broker.list_executions_since(since)
live_db.insert_fills(new_fills)
```

**Step 3** — Ensure `list_executions_since(since)` in `ibkr.py` accepts and uses the `since` parameter as a filter (it likely already has this; verify the IBKR `reqExecutions()` filter is set correctly).

**Note:** Keep the full `LIVE_FILL_LOOKBACK_DAYS` backfill on startup (readiness check path). Incremental sync is for the in-session ticker only.

### Tests to write
File: `tests/test_fill_sync_batching.py`
- `test_incremental_sync_uses_latest_fill_time`: latest fill at 10:00am → `list_executions_since` called with 10:00am as cutoff
- `test_full_backfill_on_startup`: no fills in DB → full lookback window used
- `test_idempotent_insert_no_duplicates`: same fill inserted twice → only one row in DB

---

## P2 — GAP 8: No OHLC Data Validation

### Problem
Candles from IBKR are used raw with no sanity checks. A bad bar (stuck price, data farm blip, zero-price bar) can generate a false signal. No validation exists on candle quality.

### File to modify
`src/rans/adapters/ibkr.py` — in `_parse_ib_bars()` or `fetch_candles()`

### Implementation

Add a validation function called right after candle parsing:
```python
def _validate_candles(self, candles: list[Candle], symbol: str) -> list[Candle]:
    """Filter out bad candles. Logs warnings for each filtered bar."""
    valid = []
    for c in candles:
        issues = []

        # Zero or negative prices
        if c.close <= 0 or c.open <= 0 or c.high <= 0 or c.low <= 0:
            issues.append(f"zero/negative price (close={c.close})")

        # High < Low (corrupted bar)
        if c.high < c.low:
            issues.append(f"high({c.high}) < low({c.low})")

        # Volume zero on a supposed trading bar (allow 0 volume for futures off-hours)
        # Only warn; don't filter — pre-market bars legitimately have 0 volume.

        # Price gap: if close is >50% different from previous candle's close → suspect
        if valid and abs(c.close - valid[-1].close) / valid[-1].close > 0.50:
            issues.append(
                f"50%+ price gap from prior close "
                f"({valid[-1].close:.2f} → {c.close:.2f})"
            )

        if issues:
            logger.warning(f"Filtered bad candle for {symbol} at {c.time}: {'; '.join(issues)}")
        else:
            valid.append(c)

    if len(valid) < len(candles):
        logger.warning(f"{symbol}: filtered {len(candles) - len(valid)}/{len(candles)} bad candles")

    return valid
```

Call `candles = self._validate_candles(candles, symbol)` after `_dedupe_candles()`.

If the validated candle list is too short (<10 bars remain after filtering), raise so the symbol is skipped for this tick:
```python
MIN_CANDLES_REQUIRED = 10
if len(valid) < MIN_CANDLES_REQUIRED:
    raise ValueError(
        f"Insufficient valid candles for {symbol}: {len(valid)} < {MIN_CANDLES_REQUIRED}"
    )
```

### Tests to write
File: `tests/test_candle_validation.py`
- `test_filters_zero_price_candle`: bar with `close=0` removed
- `test_filters_inverted_bar`: bar with `high < low` removed
- `test_filters_50pct_gap_bar`: bar with 60% gap from prior → removed, warning logged
- `test_valid_candles_pass_through`: normal bars → all returned unchanged
- `test_raises_on_too_few_valid_candles`: only 5 valid bars → ValueError raised

---

## P3 — GAP 9: Dashboard Has No WebSocket Push

### Problem
The live dashboard requires manual browser refresh to see updated positions, fills, and P&L. During active trading, a fill could happen between refreshes, leaving the operator unaware.

### Files to modify
`src/rans/live_dashboard/app.py` — add WebSocket endpoint
`src/rans/live_dashboard/templates/` — update frontend JS (if Jinja2 templates exist)

### Implementation

**Step 1** — Add WebSocket endpoint to `app.py`:
```python
from fastapi import WebSocket, WebSocketDisconnect
import asyncio
import json

connected_clients: list[WebSocket] = []

@app.websocket("/ws/live")
async def websocket_live(websocket: WebSocket):
    await websocket.accept()
    connected_clients.append(websocket)
    try:
        while True:
            # Send snapshot every 3 seconds
            snapshot = _get_broker_snapshot()
            await websocket.send_json({
                "type": "snapshot",
                "data": snapshot.dict(),
                "timestamp": datetime.now(timezone.utc).isoformat()
            })
            await asyncio.sleep(3)
    except WebSocketDisconnect:
        connected_clients.remove(websocket)
```

**Step 2** — Add push notification on events (fills, orders, alerts):
```python
async def broadcast_event(event_type: str, payload: dict):
    """Call this when fills/orders arrive to push to all open clients."""
    message = json.dumps({"type": event_type, "data": payload})
    disconnected = []
    for client in connected_clients:
        try:
            await client.send_text(message)
        except Exception:
            disconnected.append(client)
    for c in disconnected:
        connected_clients.remove(c)
```

**Step 3** — In dashboard frontend (JS), add WebSocket connection:
```javascript
const ws = new WebSocket(`ws://${location.host}/ws/live`);
ws.onmessage = (event) => {
    const msg = JSON.parse(event.data);
    if (msg.type === 'snapshot') updateDashboard(msg.data);
    if (msg.type === 'fill') showFillAlert(msg.data);
};
ws.onclose = () => setTimeout(() => location.reload(), 3000); // reconnect on disconnect
```

### Tests to write
File: `tests/test_dashboard_websocket.py`
- `test_websocket_connects_and_receives_snapshot`: connect to `/ws/live` → receive JSON with `type=snapshot`
- `test_websocket_snapshot_contains_positions`: active position → snapshot includes it
- `test_stale_client_removed_on_disconnect`: client disconnects → removed from `connected_clients`

---

## P3 — GAP 10: GCP Secrets Management

### Problem
Credentials (Telegram token, IBKR credentials) live in `.env` as plaintext. If the server is compromised, all secrets are exposed.

### Files to create/modify
1. Create `deploy/startup.sh` — secret injection at boot
2. Modify `deploy/rans.service` — call startup.sh before main process

### Implementation

**Step 1** — Create `deploy/startup.sh`:
```bash
#!/usr/bin/env bash
set -euo pipefail

PROJECT_ID="${GCP_PROJECT_ID:?GCP_PROJECT_ID must be set}"
SECRET_ENV_FILE="/run/rans/.env"

mkdir -p /run/rans

# Fetch each secret from GCP Secret Manager and write to runtime .env
fetch_secret() {
  local name="$1"
  local value
  value=$(gcloud secrets versions access latest --secret="$name" --project="$PROJECT_ID")
  echo "${name}=${value}" >> "$SECRET_ENV_FILE"
}

fetch_secret "TELEGRAM_BOT_TOKEN"
fetch_secret "TELEGRAM_CHAT_ID"
fetch_secret "IBKR_TWS_PASSWORD"

chmod 600 "$SECRET_ENV_FILE"
echo "Secrets written to $SECRET_ENV_FILE"
```

**Step 2** — Update `deploy/rans.service`:
```ini
[Service]
ExecStartPre=/opt/rans/deploy/startup.sh
EnvironmentFile=/run/rans/.env
ExecStart=/opt/rans/venv/bin/python -m rans.main trade
```

**Step 3** — Update `.env.example` — remove all secret values, replace with placeholders:
```
# Managed via GCP Secret Manager in production.
# For local dev, copy this file to .env and fill in values manually.
TELEGRAM_BOT_TOKEN=<from GCP Secret Manager: TELEGRAM_BOT_TOKEN>
TELEGRAM_CHAT_ID=<from GCP Secret Manager: TELEGRAM_CHAT_ID>
```

**Step 4** — Add to Terraform (`terraform/` or `deploy/terraform/`):
```hcl
resource "google_secret_manager_secret" "telegram_bot_token" {
  secret_id = "TELEGRAM_BOT_TOKEN"
  replication { automatic {} }
}

resource "google_secret_manager_secret_version" "telegram_bot_token" {
  secret  = google_secret_manager_secret.telegram_bot_token.id
  secret_data = var.telegram_bot_token  # passed via tfvars, never committed
}
```

### Verification
No unit tests needed — it's infrastructure-level. Verify via:
```bash
# On the server, after startup.sh runs:
cat /run/rans/.env  # should contain real values
systemctl status rans  # should start cleanly
```

---

## Implementation Order (Recommended)

| Priority | Gap | Effort | Risk if Skipped |
|----------|-----|--------|-----------------|
| P0 | GAP-1: Dashboard close cancels brackets | 1h | Orphaned bracket executes; naked short |
| P1 | GAP-2: Data farm stuck detection | 3h | Silent: entire session no signals |
| P1 | GAP-3: Order-DB atomicity | 2h | Orphaned positions, missing P&L records |
| P1 | GAP-4: Rejection rate circuit breaker | 2h | Flood of failing orders |
| P2 | GAP-5: Telegram rate limiting | 1h | Telegram API blocked during crisis |
| P2 | GAP-6: Slippage threshold alert | 1h | Silent execution quality degradation |
| P2 | GAP-7: Batched fill sync | 2h | Performance drain on busy days |
| P2 | GAP-8: OHLC validation | 2h | Bad data → bad signal |
| P3 | GAP-9: WebSocket push | 4h | Manual refresh only |
| P3 | GAP-10: GCP secrets | 2h | Credentials in plaintext |

---

## Verification Checklist Per Gap

After implementing each gap, run:
```bash
# Unit tests for the specific gap
pytest tests/test_<gap_name>.py -v

# Full test suite (ensure no regressions)
pytest tests/ -v

# Dry-run the system to verify no startup errors
python -m rans.main readiness-check
python -m rans.main trade --dry-run
```

Each gap implementation is complete when:
1. All tests listed in the gap's "Tests to write" section pass
2. Full test suite passes
3. Dry-run produces no new errors in logs
4. The specific failure scenario described in "Impact" is no longer possible

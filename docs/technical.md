# Technical Reference

This document captures runtime behavior and implementation-level details for live trading and backtesting.

## Live trading command

- Live mode:
  - `python -m rans.main trade`
- Live dry-run mode (no orders):
  - `python -m rans.main trade --dry-run`

`--dry-run` evaluates normal scan + constraints + sizing, logs all outcomes, and skips `place_entry_with_brackets`.

## 10-step signal flow gate

Gate order is strict and fail-closed. Any failure drops the trade.

1. Strategy is not in deleted-strategy list.
2. Strategy status is `ACTIVE` and symbol is in strategy whitelist.
3. Time window is allowed for the strategy.
4. SPY direction check from signal note (`SPYMovePct`) matches side.
5. Stock-vs-EMA20 check from signal note (`StockVsEMA20`) matches side.
6. Stop loss distance is above minimum stop threshold.
7. Entry price is above minimum entry threshold.
8. Symbol is not already open.
9. Current open position count is below max-open-positions.
10. PASS: trade is eligible to execute.

Constraints source:
- `runtime/TRADING_CONSTRAINTS.md`

Startup check command:
- `python -m rans.main trade-constraints-check`

## Live persistence

- Live order/execution DB:
  - `runtime/live/live_trades.db`
- Live engine state:
  - `runtime/live/state.json`

Runtime behavior:
- Pending entries and managed symbols are persisted through `JsonStateStore`.
- Executions are synced from IBKR and inserted into live DB for dashboard visibility.

## Backtest persistence

- Main history DB:
  - `runtime/backtest_history.db`
- Finalized run DB:
  - `runtime/backtest_finalized.db`
- Optional stream artifacts:
  - `runtime/backtest_candidates_stream.csv`
  - `runtime/backtest_events_stream.csv`
  - `runtime/backtest_progress.txt`

## Data/cache behavior

- Market data cache is enabled by default for backtests.
- Cache knobs:
  - `BACKTEST_MARKET_DATA_CACHE_ENABLED`
  - `BACKTEST_MARKET_DATA_CACHE_DIR`
  - `BACKTEST_MARKET_DATA_CACHE_TTL_SECONDS`
- Per-run cache overrides are available in CLI for backtests/futures backtests.

## Universe and isolation

- Backtest universe:
  - `config/universe_symbols.txt`
- Live universe:
  - `config/universe_symbols_spy20.txt`

Live and backtest data paths are intentionally separated to reduce cross-mode operational risk.

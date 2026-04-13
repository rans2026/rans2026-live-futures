# Architecture

This document describes the high-level structure of the RANS trading/backtesting system.

## Design goals

- Keep strategy logic isolated from broker, runtime, and persistence concerns.
- Share common contracts between live trading and backtesting.
- Keep runtime state durable so restarts can resume safely.

## Major modules

- `src/rans/strategies/`
- `src/rans/backtest/`
- `src/rans/engine/`
- `src/rans/adapters/`
- `src/rans/persistence/`
- `src/rans/dashboard/`

## Layered responsibilities

1. Domain and contracts
- `src/rans/core/interfaces.py` defines broker/notifier/universe/strategy contracts.
- `src/rans/domain/models.py` contains shared entities such as intents/trades.

2. Strategy layer
- `src/rans/strategies/` implements signal generation only.
- Strategies should not place orders or persist data directly.

3. Engine layer
- `src/rans/engine/runner.py` orchestrates live scan loops, signal gating, pending entries, and execution flow.
- `src/rans/engine/state.py` persists pending/managing state for restart safety.

4. Adapter layer
- `src/rans/adapters/ibkr.py` provides IBKR implementation of broker interface.
- `src/rans/adapters/telegram.py` provides alert/notifier implementation.
- `src/rans/adapters/universe.py` provides symbol universe providers.

5. Persistence layer
- `src/rans/persistence/backtest_db.py` stores run/trade/event history.
- `src/rans/persistence/live_db.py` stores live order placement + execution sync records.

6. UI/API layer
- `src/rans/dashboard/app.py` serves FastAPI dashboard APIs and templates.

## Runtime separation

- Live runtime and backtesting are separated by command and data path.
- Live state and live trade DB are under `runtime/live/`.
- Backtest run history is stored in `runtime/backtest_history.db`.

## End-to-end live flow

1. Universe symbols are loaded.
2. Broker candles are fetched by strategy timeframe.
3. Strategy evaluates and emits signal intent.
4. 10-step constraints gate validates signal.
5. Pending entry is queued for next execution window.
6. Execution stage computes quantity and places bracket order.
7. Fills are synced and persisted for dashboard/reporting.

## End-to-end backtest flow

1. Select symbols and strategy set.
2. Fetch/cached-load historical candles.
3. Generate candidate trades per strategy.
4. Resolve overlapping positions by max-open-position rules.
5. Persist candidate/final trades/events to SQLite.
6. Review from dashboard and quant report CLI.

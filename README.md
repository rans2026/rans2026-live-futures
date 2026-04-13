# RANS2025 Live

Lightweight IBKR live/paper trading runner for the production side of RANS2025.

Backtesting has been extracted into the sibling `rans2026-backtest` repo. That repo is self-contained and can evolve independently from live.

## Setup

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ../rans2026-platform
pip install -e .\[dev\]
cp .env.example .env
```

The live repo depends on the shared `rans-shared` package from `rans2026-platform`. For local development, install the sibling platform repo in editable mode before installing live.

Selected live futures strategy documentation:

- `docs/selected_futures_strategies.md`

## Live Commands

Build or refresh the universe:

```bash
python -m rans.main update-universe --use-nasdaq100 --incremental
```

Run the live/paper trading loop:

```bash
IB_CLIENT_ID=760 python -m rans.main trade
```

Run in gate-only dry-run mode:

```bash
IB_CLIENT_ID=760 python -m rans.main trade --dry-run
```

Turn on extra debug logging:

```bash
DEBUG=true IB_CLIENT_ID=760 python -m rans.main trade
```

Check readiness before market open:

```bash
python -m rans.main readiness-check
```

Inspect active IBKR orders and positions:

```bash
python -m rans.main list-orders
python -m rans.main list-positions
```

Run the live-only dashboard:

```bash
python -m rans.main dashboard --host 127.0.0.1 --port 8080
```

Open [http://127.0.0.1:8080](http://127.0.0.1:8080). This dashboard has no backtest routes or backtest DB dependency; it reads live DB summaries, active node state, live constraints, and IBKR position/order/fill snapshots.

Validate live trading constraints:

```bash
python -m rans.main trade-constraints-check
```

## Backtest Workspace

Use the extracted workspace for historical simulation, reports, dashboard views, market-store seeding, and all backtest tests:

```bash
cd ../rans2026-backtest
python -m rans.main backtest --duration "60 D" --strategy all --stream
python -m rans.main backtest-matrix --duration "180 D" --strategy all --risk-dollars 1000 --stream
python -m rans.main dashboard --host 127.0.0.1 --port 8080
```

No live package code imports `rans.backtest`, `rans.analytics`, `rans.dashboard`, or `BacktestDb` anymore.

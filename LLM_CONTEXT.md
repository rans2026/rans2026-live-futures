# RANS2026 Live Context

## Repo Role

`rans2026-live` is the lightweight live trading application for RANS2026.

It should stay thin and operationally focused.
Its job is to run live trading workflows while consuming shared logic from `rans2026-platform`.

## Architecture

This repo should contain:

- live CLI commands
- live broker/runtime wiring
- live dashboard
- deployment/infrastructure support
- operational scripts and documentation

This repo should not become a second home for shared trading logic.
Common trading behavior should come from `rans_shared`.

## Shared Dependency

This repo depends on:

- `rans-shared`

The dependency should be pinned to an exact platform tag for reproducibility.

Promotion model:

1. shared logic changes in `rans2026-platform`
2. validate in `rans2026-backtest`
3. tag platform release
4. bump this repo to that tag
5. verify and deploy

## Design Intent

- live must be lightweight
- backtest code must not drift into live
- shared logic should not be copied into this repo except as temporary wrappers during migration
- operational safety and clarity matter more than cleverness

## Dashboard Guidance

The live dashboard should remain live-only.
It should not depend on backtest analytics/dashboard code.
It can show live capital, buying power, P&L, orders, positions, fills, constraints, and control state.

## Local Development Notes

For local dev, install sibling platform repo first:

```bash
pip install -e ../rans2026-platform
pip install -e .[dev]
```

If a moved `.venv` becomes stale after repo renames or moves, recreate it.

## AI Guidance

When working in this repo:

- keep the repo thin
- prefer changing `rans2026-platform` for shared behavior
- only make local changes here when the concern is truly live-specific
- avoid reintroducing backtest packages, dashboards, or analytics into live


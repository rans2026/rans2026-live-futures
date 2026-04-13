from __future__ import annotations

from pathlib import Path

from rans.live_constraints import load_live_trading_constraints


def test_live_constraints_parse_global_futures_gates() -> None:
    path = Path("config/TRADING_CONSTRAINTS.md")

    constraints = load_live_trading_constraints(path)

    assert constraints.min_stop_loss_pct == 0.20
    assert constraints.min_entry_price == 20.0
    assert constraints.max_open_positions == 1

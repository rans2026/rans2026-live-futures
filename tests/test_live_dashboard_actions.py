from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from rans.live_dashboard import app as dashboard_app


def test_remove_symbol_from_state(tmp_path, monkeypatch) -> None:
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "managed_keys": ["camarilla_squeeze_reversal:MES", "camarilla_squeeze_reversal:MNQ"],
                "pending": {
                    "camarilla_squeeze_reversal:MES": {"symbol": "MES"},
                    "camarilla_squeeze_reversal:MNQ": {"symbol": "MNQ"},
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(dashboard_app.settings, "live_state_file", state_path)

    dashboard_app._remove_symbol_from_state("MES")

    payload = json.loads(state_path.read_text(encoding="utf-8"))
    assert payload["managed_keys"] == ["camarilla_squeeze_reversal:MNQ"]
    assert list(payload["pending"].keys()) == ["camarilla_squeeze_reversal:MNQ"]


def test_trade_action_round_trip(tmp_path) -> None:
    db_path = tmp_path / "live_trades.db"
    action_time = "2026-04-13T15:12:00-04:00"

    dashboard_app._record_trade_action(
        db_path=db_path,
        symbol="MES",
        strategy="camarilla_squeeze_reversal",
        side="BUY",
        qty=2,
        order_ref="RANS_REF",
        action_type="user_closed",
        action_time=action_time,
        note="dashboard_manual_close",
        cancelled_orders=2,
    )

    rows = dashboard_app._trade_actions_for_day(
        db_path,
        datetime.fromisoformat(action_time),
    )
    assert len(rows) == 1
    row = rows[0]
    assert row["symbol"] == "MES"
    assert row["action_type"] == "user_closed"
    assert row["cancelled_orders"] == 2

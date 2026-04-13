from __future__ import annotations

import sqlite3
from pathlib import Path

from rans.persistence.live_db import LiveTradeDb


def _fetch_status(db_path: Path, order_ref: str):
    with sqlite3.connect(db_path) as conn:
        return conn.execute(
            "SELECT status, close_reason FROM live_orders WHERE order_ref = ?",
            (order_ref,),
        ).fetchone()


def test_record_order_placement_sets_open_status(tmp_path: Path) -> None:
    db = LiveTradeDb(tmp_path / "live.db")
    db.init()
    db.record_order_placement(
        order_id=1,
        symbol="MES",
        strategy="strat",
        side="BUY",
        qty=2,
        signal_time="2026-04-13T15:10:00-04:00",
        placed_time="2026-04-13T15:10:30-04:00",
        planned_entry=6894.75,
        stop_loss=6873.25,
        target=6937.50,
        order_ref="REF1",
    )
    row = _fetch_status(db.db_path, "REF1")
    assert row == ("open", "")


def test_mark_user_closed_sets_user_closed_status(tmp_path: Path) -> None:
    db = LiveTradeDb(tmp_path / "live.db")
    db.init()
    db.record_order_placement(
        order_id=1,
        symbol="MES",
        strategy="strat",
        side="BUY",
        qty=2,
        signal_time="2026-04-13T15:10:00-04:00",
        placed_time="2026-04-13T15:10:30-04:00",
        planned_entry=6894.75,
        stop_loss=6873.25,
        target=6937.50,
        order_ref="REF1",
    )
    db.mark_user_closed(
        order_ref="REF1",
        status_time="2026-04-13T15:40:00-04:00",
        reason="dashboard_manual_close",
    )
    row = _fetch_status(db.db_path, "REF1")
    assert row == ("user_closed", "dashboard_manual_close")


def test_reconcile_order_statuses_marks_closed_after_round_trip(tmp_path: Path) -> None:
    db = LiveTradeDb(tmp_path / "live.db")
    db.init()
    db.record_order_placement(
        order_id=1,
        symbol="MES",
        strategy="strat",
        side="BUY",
        qty=2,
        signal_time="2026-04-13T15:10:00-04:00",
        placed_time="2026-04-13T15:10:30-04:00",
        planned_entry=6894.75,
        stop_loss=6873.25,
        target=6937.50,
        order_ref="REF1",
    )
    db.insert_fills(
        [
            {
                "exec_id": "e1",
                "symbol": "MES",
                "side": "BOT",
                "shares": 2,
                "price": 6895.0,
                "time": "2026-04-13T15:10:56-04:00",
                "order_id": 1,
                "perm_id": 1,
                "client_id": 101,
                "exchange": "CME",
                "account": "DU1",
                "order_ref": "REF1",
            },
            {
                "exec_id": "e2",
                "symbol": "MES",
                "side": "SLD",
                "shares": 2,
                "price": 6903.5,
                "time": "2026-04-13T15:39:58-04:00",
                "order_id": 2,
                "perm_id": 2,
                "client_id": 101,
                "exchange": "CME",
                "account": "DU1",
                "order_ref": "REF1",
            },
        ]
    )
    db.reconcile_order_statuses(
        open_order_refs=set(),
        open_symbols=set(),
        status_time="2026-04-13T15:40:00-04:00",
    )
    row = _fetch_status(db.db_path, "REF1")
    assert row == ("closed", "exit_fill_confirmed")


def test_recent_closed_trades_manual_reason_and_duration(tmp_path: Path) -> None:
    from datetime import datetime

    db = LiveTradeDb(tmp_path / "live.db")
    db.init()
    db.record_order_placement(
        order_id=1,
        symbol="MES",
        strategy="strat",
        side="BUY",
        qty=2,
        signal_time="2026-04-13T15:10:00-04:00",
        placed_time="2026-04-13T15:10:30-04:00",
        planned_entry=6894.75,
        stop_loss=6873.25,
        target=6937.50,
        order_ref="REF1",
    )
    db.insert_fills(
        [
            {
                "exec_id": "e1",
                "symbol": "MES",
                "side": "BOT",
                "shares": 2,
                "price": 6895.0,
                "time": "2026-04-13T15:10:56-04:00",
                "order_id": 1,
                "perm_id": 1,
                "client_id": 101,
                "exchange": "CME",
                "account": "DU1",
                "order_ref": "REF1",
            },
            {
                "exec_id": "e2",
                "symbol": "MES",
                "side": "SLD",
                "shares": 2,
                "price": 6903.5,
                "time": "2026-04-13T15:39:58-04:00",
                "order_id": 2,
                "perm_id": 2,
                "client_id": 101,
                "exchange": "CME",
                "account": "DU1",
                "order_ref": "REF1",
            },
        ]
    )
    db.mark_user_closed(
        order_ref="REF1",
        status_time="2026-04-13T15:40:00-04:00",
        reason="dashboard_manual_close",
    )

    rows = db.recent_closed_trades(datetime.fromisoformat("2026-04-13T16:00:00-04:00"))
    assert len(rows) == 1
    row = rows[0]
    assert row["symbol"] == "MES"
    assert row["pnl"] == 17.0
    assert row["reason"] == "dashboard_manual_close"
    assert row["duration"] == "29:02"


def test_recent_closed_trades_fallback_matches_force_exit_ref(tmp_path: Path) -> None:
    from datetime import datetime

    db = LiveTradeDb(tmp_path / "live.db")
    db.init()
    db.record_order_placement(
        order_id=2,
        symbol="MNQ",
        strategy="camarilla_squeeze_reversal",
        side="BUY",
        qty=2,
        signal_time="2026-04-13T15:15:00-04:00",
        placed_time="2026-04-13T15:15:20-04:00",
        planned_entry=25445.00,
        stop_loss=25379.75,
        target=25580.25,
        order_ref="ENTRY_REF",
    )
    db.insert_fills(
        [
            {
                "exec_id": "e10",
                "symbol": "MNQ",
                "side": "BOT",
                "shares": 2,
                "price": 25439.0,
                "time": "2026-04-13T15:15:56-04:00",
                "order_id": 2,
                "perm_id": 10,
                "client_id": 101,
                "exchange": "CME",
                "account": "DU1",
                "order_ref": "ENTRY_REF",
            },
            {
                "exec_id": "e11",
                "symbol": "MNQ",
                "side": "SLD",
                "shares": 2,
                "price": 25443.5,
                "time": "2026-04-13T15:45:26-04:00",
                "order_id": 3,
                "perm_id": 11,
                "client_id": 101,
                "exchange": "CME",
                "account": "DU1",
                "order_ref": "FORCE_EXIT_REF",
            },
        ]
    )

    rows = db.recent_closed_trades(datetime.fromisoformat("2026-04-13T16:00:00-04:00"))
    assert len(rows) == 1
    row = rows[0]
    assert row["symbol"] == "MNQ"
    assert row["entry"] == 25439.0
    assert row["exit"] == 25443.5
    assert row["pnl"] == 9.0


def test_trade_summary_and_session_realized_include_fallback_exit_refs(tmp_path: Path) -> None:
    from datetime import datetime

    db = LiveTradeDb(tmp_path / "live.db")
    db.init()
    db.record_order_placement(
        order_id=1,
        symbol="MES",
        strategy="strat_a",
        side="BUY",
        qty=2,
        signal_time="2026-04-13T15:10:00-04:00",
        placed_time="2026-04-13T15:10:30-04:00",
        planned_entry=6894.75,
        stop_loss=6873.25,
        target=6937.50,
        order_ref="MES_REF",
    )
    db.record_order_placement(
        order_id=2,
        symbol="MNQ",
        strategy="strat_b",
        side="BUY",
        qty=2,
        signal_time="2026-04-13T15:15:00-04:00",
        placed_time="2026-04-13T15:15:20-04:00",
        planned_entry=25445.00,
        stop_loss=25379.75,
        target=25580.25,
        order_ref="MNQ_ENTRY_REF",
    )
    db.insert_fills(
        [
            {
                "exec_id": "e1",
                "symbol": "MES",
                "side": "BOT",
                "shares": 2,
                "price": 6895.0,
                "time": "2026-04-13T15:10:56-04:00",
                "order_id": 1,
                "perm_id": 1,
                "client_id": 101,
                "exchange": "CME",
                "account": "DU1",
                "order_ref": "MES_REF",
            },
            {
                "exec_id": "e2",
                "symbol": "MES",
                "side": "SLD",
                "shares": 2,
                "price": 6903.5,
                "time": "2026-04-13T15:39:58-04:00",
                "order_id": 3,
                "perm_id": 2,
                "client_id": 101,
                "exchange": "CME",
                "account": "DU1",
                "order_ref": "MES_REF",
            },
            {
                "exec_id": "e3",
                "symbol": "MNQ",
                "side": "BOT",
                "shares": 2,
                "price": 25439.0,
                "time": "2026-04-13T15:15:56-04:00",
                "order_id": 2,
                "perm_id": 3,
                "client_id": 101,
                "exchange": "CME",
                "account": "DU1",
                "order_ref": "MNQ_ENTRY_REF",
            },
            {
                "exec_id": "e4",
                "symbol": "MNQ",
                "side": "SLD",
                "shares": 1,
                "price": 25443.5,
                "time": "2026-04-13T15:45:26-04:00",
                "order_id": 4,
                "perm_id": 4,
                "client_id": 101,
                "exchange": "CME",
                "account": "DU1",
                "order_ref": "MNQ_FORCE_EXIT_REF",
            },
            {
                "exec_id": "e5",
                "symbol": "MNQ",
                "side": "SLD",
                "shares": 1,
                "price": 25468.75,
                "time": "2026-04-13T15:45:26-04:00",
                "order_id": 4,
                "perm_id": 5,
                "client_id": 101,
                "exchange": "CME",
                "account": "DU1",
                "order_ref": "MNQ_FORCE_EXIT_REF",
            },
        ]
    )

    day = datetime.fromisoformat("2026-04-13T16:00:00-04:00")
    summary = db.trade_summary(day)
    realized = db.session_realized_pnl(day)

    assert summary.trades == 2
    assert summary.total_pnl == 51.25
    assert realized == 51.25

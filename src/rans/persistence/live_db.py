from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from rans_shared.persistence.live_db import (
    LiveTradeDb as SharedLiveTradeDb,
    RejectedOrderSummary,
    SlippageSummary,
    TradeSummary,
)


class LiveTradeDb(SharedLiveTradeDb):
    def _distinct_live_orders(self) -> list[sqlite3.Row]:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT id, symbol, strategy, side, qty, signal_time, placed_time,
                       planned_entry, stop_loss, target, order_ref, status, close_reason
                FROM live_orders
                ORDER BY id DESC
                """
            ).fetchall()
        seen_refs: set[str] = set()
        out: list[sqlite3.Row] = []
        for row in rows:
            order_ref = str(row["order_ref"] or "")
            if not order_ref or order_ref in seen_refs:
                continue
            seen_refs.add(order_ref)
            out.append(row)
        return out

    @staticmethod
    def _side_mapping(side: str) -> tuple[str, set[str]]:
        normalized = str(side or "").upper()
        if normalized == "BUY":
            return "BOT", {"SLD", "SOLD"}
        return "SLD", {"BOT", "BUY"}

    def _closed_trade_rows_for_day(self, session_day, *, limit: int = 500) -> list[dict]:
        day_prefix = session_day.date().isoformat()
        out: list[dict] = []
        for row in self._distinct_live_orders():
            bundle = self._trade_exit_bundle(row)
            if bundle is None:
                continue
            if not str(bundle["exit_time"]).startswith(day_prefix):
                continue
            reason = str(row["close_reason"] or "").strip()
            if not reason:
                status = str(row["status"] or "").strip().lower()
                if status == "user_closed":
                    reason = "user_closed"
                else:
                    stop_loss = float(row["stop_loss"])
                    target = float(row["target"])
                    if abs(float(bundle["exit_price"]) - target) <= 0.02:
                        reason = "target_hit"
                    elif abs(float(bundle["exit_price"]) - stop_loss) <= 0.02:
                        reason = "stop_loss"
                    else:
                        reason = "closed"

            duration = ""
            entry_time = str(bundle["entry_time"] or "")
            exit_time = str(bundle["exit_time"] or "")
            try:
                start = datetime.fromisoformat(entry_time)
                end = datetime.fromisoformat(exit_time)
                seconds = int((end - start).total_seconds())
                if seconds < 0:
                    seconds = 0
                hours, rem = divmod(seconds, 3600)
                minutes, secs = divmod(rem, 60)
                duration = f"{hours:02d}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"
            except Exception:
                duration = ""

            out.append(
                {
                    "date": exit_time,
                    "symbol": str(row["symbol"]),
                    "entry": float(bundle["entry_price"]),
                    "exit": float(bundle["exit_price"]),
                    "pnl": float(bundle["pnl"]),
                    "reason": reason,
                    "duration": duration,
                    "order_ref": str(row["order_ref"]),
                    "strategy": str(row["strategy"]),
                }
            )
        out.sort(key=lambda row: str(row["date"]), reverse=True)
        return out[:limit]

    def _trade_exit_bundle(self, row: sqlite3.Row) -> dict | None:
        order_ref = str(row["order_ref"] or "")
        symbol = str(row["symbol"] or "")
        entry_side, exit_sides = self._side_mapping(str(row["side"] or ""))
        qty = float(row["qty"] or 0)
        if not order_ref or not symbol or qty <= 0:
            return None

        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            entry_fills = conn.execute(
                """
                SELECT side, shares, price, exec_time, order_ref
                FROM live_fills
                WHERE order_ref = ?
                  AND side = ?
                ORDER BY exec_time ASC, id ASC
                """,
                (order_ref, entry_side),
            ).fetchall()
            if not entry_fills:
                return None
            entry_qty = sum(float(fill["shares"]) for fill in entry_fills)
            if entry_qty <= 0:
                return None
            entry_notional = sum(float(fill["shares"]) * float(fill["price"]) for fill in entry_fills)
            entry_price = entry_notional / entry_qty
            entry_time = str(entry_fills[0]["exec_time"])

            exit_fills = conn.execute(
                """
                SELECT side, shares, price, exec_time, order_ref
                FROM live_fills
                WHERE order_ref = ?
                  AND side IN ({})
                ORDER BY exec_time ASC, id ASC
                """.format(",".join("?" for _ in exit_sides)),
                (order_ref, *tuple(exit_sides)),
            ).fetchall()

            if not exit_fills:
                candidates = conn.execute(
                    """
                    SELECT side, shares, price, exec_time, order_ref
                    FROM live_fills
                    WHERE symbol = ?
                      AND side IN ({})
                      AND exec_time > ?
                    ORDER BY exec_time ASC, id ASC
                    """.format(",".join("?" for _ in exit_sides)),
                    (symbol, *tuple(exit_sides), entry_time),
                ).fetchall()
                running_qty = 0.0
                chosen: list[sqlite3.Row] = []
                for fill in candidates:
                    chosen.append(fill)
                    running_qty += float(fill["shares"])
                    if running_qty >= entry_qty:
                        break
                exit_fills = chosen

            if not exit_fills:
                return None

            exit_qty = sum(float(fill["shares"]) for fill in exit_fills)
            if exit_qty <= 0:
                return None
            exit_notional = sum(float(fill["shares"]) * float(fill["price"]) for fill in exit_fills)
            exit_price = exit_notional / exit_qty
            exit_time = str(exit_fills[-1]["exec_time"])
            pnl = (
                (exit_price - entry_price) * min(entry_qty, exit_qty)
                if str(row["side"]).upper() == "BUY"
                else (entry_price - exit_price) * min(entry_qty, exit_qty)
            )

        return {
            "entry_price": round(entry_price, 4),
            "entry_time": entry_time,
            "entry_qty": entry_qty,
            "exit_price": round(exit_price, 4),
            "exit_time": exit_time,
            "exit_qty": exit_qty,
            "pnl": round(pnl, 2),
        }

    def init(self) -> None:
        super().init()
        with sqlite3.connect(self.db_path) as conn:
            columns = {
                row[1]
                for row in conn.execute("PRAGMA table_info(live_orders)").fetchall()
            }
            if "status" not in columns:
                conn.execute(
                    "ALTER TABLE live_orders ADD COLUMN status TEXT NOT NULL DEFAULT 'open';"
                )
            if "status_updated_time" not in columns:
                conn.execute(
                    "ALTER TABLE live_orders ADD COLUMN status_updated_time TEXT NOT NULL DEFAULT '';"
                )
            if "closed_time" not in columns:
                conn.execute(
                    "ALTER TABLE live_orders ADD COLUMN closed_time TEXT NOT NULL DEFAULT '';"
                )
            if "close_reason" not in columns:
                conn.execute(
                    "ALTER TABLE live_orders ADD COLUMN close_reason TEXT NOT NULL DEFAULT '';"
                )
            conn.execute(
                """
                UPDATE live_orders
                SET status = CASE WHEN status = '' THEN 'open' ELSE status END
                WHERE status IS NULL OR status = '';
                """
            )

    def record_order_placement(
        self,
        *,
        order_id: int,
        symbol: str,
        strategy: str,
        side: str,
        qty: int,
        signal_time: str,
        placed_time: str,
        planned_entry: float,
        stop_loss: float,
        target: float,
        order_ref: str,
        blacklisted: bool = False,
    ) -> None:
        super().record_order_placement(
            order_id=order_id,
            symbol=symbol,
            strategy=strategy,
            side=side,
            qty=qty,
            signal_time=signal_time,
            placed_time=placed_time,
            planned_entry=planned_entry,
            stop_loss=stop_loss,
            target=target,
            order_ref=order_ref,
            blacklisted=blacklisted,
        )
        self.update_order_status(
            order_ref=order_ref,
            status="open",
            status_time=placed_time,
            close_reason="",
        )

    def update_order_status(
        self,
        *,
        order_ref: str,
        status: str,
        status_time: str,
        close_reason: str = "",
    ) -> None:
        if not order_ref:
            return
        closed_time = status_time if status in {"closed", "cancelled", "user_closed"} else ""
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                UPDATE live_orders
                SET status = ?,
                    status_updated_time = ?,
                    closed_time = CASE WHEN ? != '' THEN ? ELSE closed_time END,
                    close_reason = CASE WHEN ? != '' THEN ? ELSE close_reason END
                WHERE order_ref = ?;
                """,
                (
                    status,
                    status_time,
                    closed_time,
                    closed_time,
                    close_reason,
                    close_reason,
                    order_ref,
                ),
            )

    def mark_user_closed(self, *, order_ref: str, status_time: str, reason: str) -> None:
        self.update_order_status(
            order_ref=order_ref,
            status="user_closed",
            status_time=status_time,
            close_reason=reason,
        )

    def update_order_target(self, *, order_ref: str, target: float) -> None:
        if not order_ref:
            return
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                UPDATE live_orders
                SET target = ?
                WHERE order_ref = ?;
                """,
                (float(target), order_ref),
            )

    def reconcile_order_statuses(
        self,
        *,
        open_order_refs: set[str],
        open_symbols: set[str],
        status_time: str,
    ) -> None:
        orders = self._distinct_live_orders()
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            for row in orders:
                order_ref = str(row["order_ref"] or "")
                if not order_ref:
                    continue
                symbol = str(row["symbol"] or "")
                side = str(row["side"] or "").upper()
                current_status = str(row["status"] or "open")
                bundle = self._trade_exit_bundle(row)
                has_entry_fill = bundle is not None
                has_exit_fill = bundle is not None and float(bundle["exit_qty"]) > 0

                if current_status == "user_closed" and symbol not in open_symbols and order_ref not in open_order_refs:
                    next_status = "user_closed"
                    close_reason = "dashboard_manual_close"
                elif order_ref in open_order_refs or symbol in open_symbols:
                    next_status = "filled" if has_entry_fill else "open"
                    close_reason = ""
                elif has_entry_fill and has_exit_fill:
                    next_status = "closed" if current_status != "user_closed" else "user_closed"
                    close_reason = "exit_fill_confirmed" if current_status != "user_closed" else "dashboard_manual_close"
                elif has_entry_fill:
                    next_status = "filled"
                    close_reason = ""
                else:
                    next_status = "cancelled"
                    close_reason = "ib_reconciled_closed"

                if next_status != current_status or close_reason:
                    closed_time = status_time if next_status in {"closed", "cancelled", "user_closed"} else ""
                    conn.execute(
                        """
                        UPDATE live_orders
                        SET status = ?,
                            status_updated_time = ?,
                            closed_time = CASE WHEN ? != '' THEN ? ELSE closed_time END,
                            close_reason = CASE WHEN ? != '' THEN ? ELSE close_reason END
                        WHERE id = ?;
                        """,
                        (
                            next_status,
                            status_time,
                            closed_time,
                            closed_time,
                            close_reason,
                            close_reason,
                            int(row["id"]),
                        ),
                    )

    def recent_closed_trades(self, session_day, *, limit: int = 20) -> list[dict]:
        return self._closed_trade_rows_for_day(session_day, limit=limit)

    def trade_summary(self, session_day) -> TradeSummary:
        day_prefix = session_day.date().isoformat()
        trades = self._closed_trade_rows_for_day(session_day, limit=500)
        pnls = [float(row["pnl"]) for row in trades]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]
        return TradeSummary(
            session_day=day_prefix,
            total_pnl=round(sum(pnls), 2),
            trades=len(pnls),
            wins=len(wins),
            losses=len(losses),
            largest_win=round(max(wins), 2) if wins else None,
            largest_loss=round(min(losses), 2) if losses else None,
            avg_win=round(sum(wins) / len(wins), 2) if wins else None,
            avg_loss=round(sum(losses) / len(losses), 2) if losses else None,
        )

    def session_realized_pnl(self, session_day) -> float:
        trades = self._closed_trade_rows_for_day(session_day, limit=500)
        return round(sum(float(row["pnl"]) for row in trades), 2)


__all__ = [
    "LiveTradeDb",
    "TradeSummary",
    "SlippageSummary",
    "RejectedOrderSummary",
]

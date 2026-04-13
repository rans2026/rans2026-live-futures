from __future__ import annotations

import logging
import os
import sqlite3
import time
from collections import Counter, defaultdict
from datetime import timedelta
from pathlib import Path

from rans_shared.domain.models import TradeIntent
from rans_shared.core.risk import compute_quantity
from rans_shared.engine.runner import StrategyRunner as SharedStrategyRunner
from rans_shared.engine.state import PendingEntry
from rans_shared.engine.runner import _format_counter, _strategy_bar_size_minutes
from rans_shared.live_control import load_live_control_state

from rans.adapters.futures_contracts import FUTURES_CONTRACT_SPECS
from rans.live_constraints import (
    is_deleted_strategy,
    is_strategy_active,
    is_symbol_whitelisted,
    is_time_allowed,
    load_live_trading_constraints,
)

logger = logging.getLogger(__name__)


class StrategyRunner(SharedStrategyRunner):
    FIXED_FUTURES_QTY = 2

    @staticmethod
    def _uses_fixed_futures_qty(symbol: str) -> bool:
        return str(symbol or "").strip().upper() in FUTURES_CONTRACT_SPECS

    @staticmethod
    def _debug_enabled() -> bool:
        raw = os.getenv("DEBUG", "")
        return raw.strip().lower() in {"1", "true", "yes", "on"}

    def _passes_signal_flow_constraints(
        self,
        *,
        signal: TradeIntent,
        symbol: str,
        now,
        open_symbols: set[str],
        open_count: int,
    ) -> tuple[bool, str | None]:
        constraints = self._constraints
        if constraints is None:
            logger.info(
                "Signal gate [0] DROP %s %s %s: constraints unavailable (%s)",
                signal.strategy,
                symbol,
                signal.side,
                self._constraints_load_error or "unknown error",
            )
            return False, "constraints_unavailable"

        if is_deleted_strategy(constraints, signal.strategy):
            return False, "deleted_strategy"
        if not is_strategy_active(constraints, signal.strategy):
            return False, "inactive_strategy"
        if not is_symbol_whitelisted(constraints, signal.strategy, symbol):
            return False, "symbol_not_whitelisted"
        if not is_time_allowed(constraints, signal.strategy, now):
            return False, "outside_time_window"

        entry = float(signal.entry_price)
        stop = float(signal.stop_loss)
        if entry <= 0:
            return False, "invalid_entry_price"
        stop_dist_pct = (abs(entry - stop) / entry) * 100.0
        if stop_dist_pct < constraints.min_stop_loss_pct:
            return False, "stop_too_tight"
        if entry < constraints.min_entry_price:
            return False, "below_min_price"
        if symbol in open_symbols:
            return False, "symbol_overlap"
        return True, None

    def _load_trading_constraints(self) -> None:
        path = Path(self.settings.live_constraints_file)
        try:
            self._constraints = load_live_trading_constraints(path)
            self._constraints_load_error = None
            logger.info("Loaded live trading constraints from %s", path)
        except Exception as exc:
            self._constraints = None
            self._constraints_load_error = str(exc)
            logger.error("Failed to load live trading constraints from %s: %s", path, exc)

    def _managed_symbols(self) -> set[str]:
        return {key.split(":", 1)[1] if ":" in key else key for key in self.state.managed_keys}

    def _latest_live_order_row(self, *, strategy: str, symbol: str) -> dict | None:
        if self.live_db is None:
            return None
        with sqlite3.connect(self.live_db.db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = None
            if strategy:
                row = conn.execute(
                    """
                    SELECT order_id, symbol, strategy, side, qty, signal_time, placed_time,
                           planned_entry, stop_loss, target, order_ref
                    FROM live_orders
                    WHERE strategy = ? AND symbol = ?
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (strategy, symbol),
                ).fetchone()
            if row is None:
                row = conn.execute(
                    """
                    SELECT order_id, symbol, strategy, side, qty, signal_time, placed_time,
                           planned_entry, stop_loss, target, order_ref
                    FROM live_orders
                    WHERE symbol = ?
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (symbol,),
                ).fetchone()
        return dict(row) if row is not None else None

    def _order_has_fill(self, *, order_ref: str) -> bool:
        if self.live_db is None or not order_ref:
            return False
        with sqlite3.connect(self.live_db.db_path) as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM live_fills WHERE order_ref = ?",
                (order_ref,),
            ).fetchone()
        return bool((row[0] if row else 0) or 0)

    def _planned_qty(self, *, symbol: str, entry_price: float, stop_loss: float) -> int:
        if self._uses_fixed_futures_qty(symbol):
            return self.FIXED_FUTURES_QTY
        equity = self.broker.account_equity()
        return int(
            compute_quantity(
                equity=equity,
                risk_pct=self.settings.risk_per_trade_pct,
                entry=entry_price,
                stop=stop_loss,
                risk_dollars=self.settings.risk_per_trade_dollars,
            )
        )

    def _reconcile_live_order_statuses(self) -> None:
        if self.live_db is None or not hasattr(self.live_db, "reconcile_order_statuses"):
            return
        try:
            open_order_rows = self.broker.list_open_orders() if hasattr(self.broker, "list_open_orders") else []
        except Exception as exc:
            logger.warning("Could not fetch open orders for live DB reconciliation: %s", exc)
            open_order_rows = []
        try:
            open_symbols = {
                str(position.symbol)
                for position in self.broker.open_positions()
                if getattr(position, "quantity", 0) != 0
            }
        except Exception as exc:
            logger.warning("Could not fetch open positions for live DB reconciliation: %s", exc)
            open_symbols = set()
        open_order_refs = {
            str(row.get("order_ref") or "")
            for row in open_order_rows
            if str(row.get("order_ref") or "")
        }
        try:
            self.live_db.reconcile_order_statuses(
                open_order_refs=open_order_refs,
                open_symbols=open_symbols,
                status_time=self.clock.now().isoformat(),
            )
        except Exception as exc:
            logger.warning("Live order status reconciliation failed: %s", exc)

    def _track_blocked_trade(
        self,
        *,
        now,
        symbol: str,
        strategy: str,
        side: str,
        entry_price: float,
        stop_loss: float,
        target: float,
        signal_time,
        reason: str,
        detail: str,
        existing_side: str | None = None,
    ) -> None:
        if existing_side:
            detail = f"{detail} (existing side: {existing_side})"
        logger.info(
            "Blocked conflicting trade: strategy=%s symbol=%s side=%s reason=%s detail=%s entry=%.4f stop=%.4f target=%.4f",
            strategy,
            symbol,
            side,
            reason,
            detail,
            entry_price,
            stop_loss,
            target,
        )
        self.notifier.alert(
            "\n".join(
                [
                    f"Blocked Trade: {symbol}",
                    f"Strategy: {strategy}",
                    f"Side: {side}",
                    f"Reason: {detail}",
                    f"Planned Entry: {entry_price:.2f}",
                    f"SL: {stop_loss:.2f}",
                    f"Target: {target:.2f}",
                ]
            )
        )
        if self.live_db is None:
            return
        try:
            qty = self._planned_qty(symbol=symbol, entry_price=entry_price, stop_loss=stop_loss)
        except Exception as exc:
            logger.warning("Could not compute blocked-trade qty for %s: %s", symbol, exc)
            return
        if qty <= 0:
            return
        self.live_db.record_rejected_order(
            symbol=symbol,
            strategy=strategy,
            side=side,
            qty=qty,
            planned_entry=entry_price,
            stop_loss=stop_loss,
            target=target,
            signal_time=signal_time.isoformat() if hasattr(signal_time, "isoformat") else str(signal_time),
            rejected_time=now.isoformat() if hasattr(now, "isoformat") else str(now),
            reject_reason=reason,
        )

    def _record_rejected_signal(
        self,
        *,
        now,
        signal: TradeIntent,
        reject_reason: str,
    ) -> None:
        if self.live_db is None:
            return
        try:
            qty = self._planned_qty(
                symbol=signal.symbol,
                entry_price=float(signal.entry_price),
                stop_loss=float(signal.stop_loss),
            )
        except Exception as exc:
            logger.warning(
                "Could not compute rejected-signal qty for %s (%s): %s",
                signal.symbol,
                reject_reason,
                exc,
            )
            return
        if qty <= 0:
            return
        self.live_db.record_rejected_order(
            symbol=signal.symbol,
            strategy=signal.strategy,
            side=signal.side,
            qty=qty,
            planned_entry=float(signal.entry_price),
            stop_loss=float(signal.stop_loss),
            target=float(signal.target),
            signal_time=signal.signal_time.isoformat() if hasattr(signal.signal_time, "isoformat") else str(signal.signal_time),
            rejected_time=now.isoformat() if hasattr(now, "isoformat") else str(now),
            reject_reason=reject_reason,
        )

    def _tick(self, now):
        if self._debug_enabled():
            logger.debug(
                "Tick start: ts=%s pending=%d managed=%d dry_run=%s",
                now.strftime("%Y-%m-%d %H:%M:%S"),
                len(self.state.pending),
                len(self.state.managed_keys),
                self.dry_run,
            )
        control_state = load_live_control_state(
            Path(self.settings.live_active_node_state_file),
            self.settings.live_node_name,
        )
        if control_state.active_node != self.settings.live_node_name:
            if self._last_passive_node_logged != control_state.active_node:
                logger.info(
                    "Node passive: this_node=%s active_node=%s updated_at=%s",
                    self.settings.live_node_name,
                    control_state.active_node,
                    control_state.updated_at or "unknown",
                )
                self._last_passive_node_logged = control_state.active_node
            return
        self._last_passive_node_logged = None
        if not self.clock.in_session(now):
            return

        self._sync_live_fills()
        self._close_orphaned_managed_positions()
        self._manage_trailing_stops(now)

        if self.clock.should_force_exit(now, self.settings.force_exit_hour, self.settings.force_exit_minute):
            self._force_exit_all()
            self._post_session_report(now)
            return

        self._execute_pending_entries(now)

        scan_bar_size = min(
            (_strategy_bar_size_minutes(strategy, self.settings.trade_bar_size_minutes) for strategy in self.strategies),
            default=self.settings.trade_bar_size_minutes,
        )
        if not self.clock.is_new_bar_close_window(now, scan_bar_size):
            return

        bucket = (now.year, now.month, now.day, now.hour, now.minute)
        if self.last_scan_bucket == bucket:
            return
        self.last_scan_bucket = bucket
        self._scan_for_signals(now)

    def _scan_for_signals(self, now):
        self._refresh_symbol_blacklist()
        if self._daily_loss_limit_breached(now):
            logger.warning(
                "Futures scan heartbeat [%s]: skipped (daily loss circuit breaker active)",
                now.strftime("%Y-%m-%d %H:%M:%S"),
            )
            return

        symbols = self.universe.symbols()
        stats = {
            "symbols_total": len(symbols),
            "symbols_scanned": 0,
            "pending_skips": 0,
            "managed_skips": 0,
            "signals": 0,
            "errors": 0,
            "blacklist_skips": 0,
            "allowlist_skips": 0,
        }
        raw_signals_by_strategy: Counter[str] = Counter()
        accepted_signals_by_strategy: Counter[str] = Counter()
        gate_drop_counts: Counter[str] = Counter()
        gate_drop_by_strategy: dict[str, Counter[str]] = defaultdict(Counter)

        if not self.clock.can_open_new_positions(
            now,
            self.settings.ignore_new_entries_after_hour,
            self.settings.ignore_new_entries_after_minute,
        ):
            logger.info(
                "Futures scan heartbeat [%s]: skipped (past new-entry cutoff), symbols=%d pending=%d managed=%d",
                now.strftime("%Y-%m-%d %H:%M:%S"),
                len(symbols),
                len(self.state.pending),
                len(self.state.managed_keys),
            )
            return

        open_positions = [p for p in self.broker.open_positions() if p.quantity != 0]
        open_symbols = {p.symbol for p in open_positions}
        current_open = len(open_positions)
        pending_symbols = {v.symbol for v in self.state.pending.values()}
        managed_symbols = self._managed_symbols()
        combined_open = open_symbols | pending_symbols | managed_symbols
        if self._debug_enabled():
            logger.debug(
                "Scan context: symbols=%d open_symbols=%s pending_symbols=%s managed_symbols=%s active_constraints=%s",
                len(symbols),
                sorted(open_symbols),
                sorted(pending_symbols),
                sorted(managed_symbols),
                self._constraints is not None,
            )

        for symbol in symbols:
            stats["symbols_scanned"] += 1
            try:
                candles_by_bar_size: dict[int, list] = {}
                for strategy in self.strategies:
                    if self._constraints is not None and not is_strategy_active(self._constraints, strategy.name):
                        normalized = str(strategy.name).lower()
                        if normalized not in self._logged_inactive_strategies:
                            logger.info("Live futures skip: strategy %s is not ACTIVE in trading constraints", strategy.name)
                            self._logged_inactive_strategies.add(normalized)
                        continue
                    strategy_bar_size = _strategy_bar_size_minutes(strategy, self.settings.trade_bar_size_minutes)
                    candles = candles_by_bar_size.get(strategy_bar_size)
                    if candles is None:
                        candles = self.broker.fetch_recent_candles(symbol, self.settings.lookback_bars, bar_size_minutes=strategy_bar_size)
                        candles_by_bar_size[strategy_bar_size] = candles
                        if self._debug_enabled():
                            last_bar_ts = candles[-1].timestamp.isoformat() if candles else "none"
                            logger.debug(
                                "Fetched candles: symbol=%s strategy=%s bar_size=%sm bars=%d last_bar_ts=%s",
                                symbol,
                                strategy.name,
                                strategy_bar_size,
                                len(candles),
                                last_bar_ts,
                            )
                    if self._is_symbol_blacklisted(strategy.name, symbol):
                        stats["blacklist_skips"] += 1
                        continue
                    if not self._is_symbol_allowed(strategy.name, symbol):
                        stats["allowlist_skips"] += 1
                        continue
                    strategy_key = f"{strategy.name}:{symbol}"
                    if strategy_key in self.state.pending:
                        stats["pending_skips"] += 1
                        continue
                    if strategy_key in self.state.managed_keys:
                        stats["managed_skips"] += 1
                        continue

                    signal = strategy.evaluate(symbol, candles, now, allowed_side="BOTH")
                    if not signal:
                        continue
                    if self._debug_enabled():
                        logger.debug(
                            "Signal candidate: strategy=%s symbol=%s side=%s entry=%.4f stop=%.4f target=%.4f note=%s",
                            signal.strategy,
                            symbol,
                            signal.side,
                            float(signal.entry_price),
                            float(signal.stop_loss),
                            float(signal.target),
                            signal.signal_note,
                        )
                    raw_signals_by_strategy[strategy.name] += 1
                    if symbol in pending_symbols and symbol not in open_symbols:
                        stats["pending_skips"] += 1
                        gate_drop_counts["pending_queue_overlap"] += 1
                        gate_drop_by_strategy[strategy.name]["pending_queue_overlap"] += 1
                        if self._debug_enabled():
                            logger.debug(
                                "Signal dropped: strategy=%s symbol=%s reason=pending_queue_overlap",
                                strategy.name,
                                symbol,
                            )
                        continue
                    if symbol in managed_symbols:
                        gate_drop_counts["managed_symbol_overlap"] += 1
                        gate_drop_by_strategy[strategy.name]["managed_symbol_overlap"] += 1
                        self._track_blocked_trade(
                            now=now,
                            symbol=symbol,
                            strategy=signal.strategy,
                            side=signal.side,
                            entry_price=float(signal.entry_price),
                            stop_loss=float(signal.stop_loss),
                            target=float(signal.target),
                            signal_time=signal.signal_time,
                            reason="conflicting_live_trade",
                            detail="symbol already has a live managed trade/order",
                        )
                        if self._debug_enabled():
                            logger.debug(
                                "Signal dropped: strategy=%s symbol=%s reason=managed_symbol_overlap",
                                strategy.name,
                                symbol,
                            )
                        continue
                    signal_allowed, drop_reason = self._passes_signal_flow_constraints(
                        signal=signal,
                        symbol=symbol,
                        now=now,
                        open_symbols=combined_open,
                        open_count=current_open,
                    )
                    if not signal_allowed:
                        if drop_reason:
                            gate_drop_counts[drop_reason] += 1
                            gate_drop_by_strategy[strategy.name][drop_reason] += 1
                            self._record_rejected_signal(
                                now=now,
                                signal=signal,
                                reject_reason=drop_reason,
                            )
                            if self._debug_enabled():
                                logger.debug(
                                    "Signal dropped: strategy=%s symbol=%s reason=%s",
                                    strategy.name,
                                    symbol,
                                    drop_reason,
                                )
                        continue
                    stats["signals"] += 1
                    accepted_signals_by_strategy[strategy.name] += 1
                    execute_at = candles[-1].timestamp + timedelta(minutes=strategy_bar_size)
                    self.state.pending[strategy_key] = PendingEntry(
                        key=strategy_key,
                        symbol=symbol,
                        side=signal.side,
                        execute_at=execute_at,
                        entry_price=signal.entry_price,
                        stop_loss=signal.stop_loss,
                        target=signal.target,
                        strategy=signal.strategy,
                        signal_time=now,
                        signal_note=signal.signal_note,
                    )
                    if self._debug_enabled():
                        logger.debug(
                            "Pending entry queued: key=%s execute_at=%s side=%s entry=%.4f stop=%.4f target=%.4f",
                            strategy_key,
                            execute_at.isoformat(),
                            signal.side,
                            float(signal.entry_price),
                            float(signal.stop_loss),
                            float(signal.target),
                        )
                    self.notifier.alert(
                        "\n".join(
                            [
                                f"Futures Signal: {signal.strategy}",
                                f"Symbol: {symbol}",
                                f"Side: {signal.side}",
                                f"Alert Time (ET): {now.strftime('%Y-%m-%d %H:%M:%S')}",
                                f"Planned Entry (next candle): {signal.entry_price:.2f}",
                                f"SL: {signal.stop_loss:.2f}",
                                f"Target (1:{self.settings.rr_target:.2f}): {signal.target:.2f}",
                            ]
                        )
                    )
            except Exception as exc:
                logger.warning("Skipping %s during futures scan: %s", symbol, exc)
                stats["errors"] += 1
                continue

        logger.info(
            (
                "Futures scan heartbeat [%s]: symbols=%d scanned=%d signals=%d pending_skips=%d "
                "managed_skips=%d blacklist_skips=%d errors=%d allowlist_skips=%d raw_by_strategy=%s accepted_by_strategy=%s drops=%s open_positions=%d pending_entries=%d"
            ),
            now.strftime("%Y-%m-%d %H:%M:%S"),
            stats["symbols_total"],
            stats["symbols_scanned"],
            stats["signals"],
            stats["pending_skips"],
            stats["managed_skips"],
            stats["blacklist_skips"],
            stats["errors"],
            stats["allowlist_skips"],
            _format_counter(raw_signals_by_strategy),
            _format_counter(accepted_signals_by_strategy),
            _format_counter(gate_drop_counts),
            current_open,
            len(self.state.pending),
        )

    def _execute_pending_entries(self, now):
        if not self.state.pending:
            return
        open_symbols = {p.symbol for p in self.broker.open_positions() if p.quantity != 0}
        managed_symbols = self._managed_symbols()
        if self._debug_enabled():
            logger.debug(
                "Pending execution pass: now=%s open_symbols=%s managed_symbols=%s pending_keys=%s",
                now.strftime("%Y-%m-%d %H:%M:%S"),
                sorted(open_symbols),
                sorted(managed_symbols),
                sorted(self.state.pending.keys()),
            )
        for key, pending in list(self.state.pending.items()):
            symbol = pending.symbol
            if now < pending.execute_at:
                if self._debug_enabled():
                    logger.debug(
                        "Pending not ready: key=%s symbol=%s execute_at=%s",
                        key,
                        symbol,
                        pending.execute_at.isoformat(),
                    )
                continue
            if self._is_symbol_blacklisted(pending.strategy, symbol):
                self.notifier.alert(f"Skipped {symbol}: symbol is blacklisted for live trading")
                del self.state.pending[key]
                continue
            if not self._is_symbol_allowed(pending.strategy, symbol):
                self.notifier.alert(f"Skipped {symbol}: symbol is not in strategy allowlist")
                del self.state.pending[key]
                continue
            if not self.clock.can_open_new_positions(now, self.settings.ignore_new_entries_after_hour, self.settings.ignore_new_entries_after_minute):
                self.notifier.alert(
                    f"Skipped {symbol}: entry at/after cutoff {self.settings.ignore_new_entries_after_hour:02d}:{self.settings.ignore_new_entries_after_minute:02d} ET"
                )
                del self.state.pending[key]
                continue
            if symbol in open_symbols:
                existing_position = next((p for p in self.broker.open_positions() if p.quantity != 0 and p.symbol == symbol), None)
                existing_side = None
                if existing_position is not None:
                    existing_side = "BUY" if float(existing_position.quantity) > 0 else "SELL"
                detail = "symbol already has an open live position"
                if existing_side and existing_side != pending.side:
                    detail = "opposite-side conflict: symbol already has an open live position"
                self._track_blocked_trade(
                    now=now,
                    symbol=symbol,
                    strategy=pending.strategy,
                    side=pending.side,
                    entry_price=float(pending.entry_price),
                    stop_loss=float(pending.stop_loss),
                    target=float(pending.target),
                    signal_time=pending.signal_time,
                    reason="conflicting_live_trade",
                    detail=detail,
                    existing_side=existing_side,
                )
                del self.state.pending[key]
                continue
            if symbol in managed_symbols:
                self._track_blocked_trade(
                    now=now,
                    symbol=symbol,
                    strategy=pending.strategy,
                    side=pending.side,
                    entry_price=float(pending.entry_price),
                    stop_loss=float(pending.stop_loss),
                    target=float(pending.target),
                    signal_time=pending.signal_time,
                    reason="conflicting_live_trade",
                    detail="symbol already has a managed live trade/order",
                )
                del self.state.pending[key]
                continue
            if self._uses_fixed_futures_qty(symbol):
                qty = self.FIXED_FUTURES_QTY
            else:
                equity = self.broker.account_equity()
                qty = compute_quantity(
                    equity=equity,
                    risk_pct=self.settings.risk_per_trade_pct,
                    entry=pending.entry_price,
                    stop=pending.stop_loss,
                    risk_dollars=self.settings.risk_per_trade_dollars,
                )
            if self._debug_enabled():
                logger.debug(
                    "Execution sizing: key=%s symbol=%s fixed_futures=%s qty=%s entry=%.4f stop=%.4f target=%.4f",
                    key,
                    symbol,
                    self._uses_fixed_futures_qty(symbol),
                    qty,
                    float(pending.entry_price),
                    float(pending.stop_loss),
                    float(pending.target),
                )
            if qty <= 0:
                self.notifier.alert(f"Skipped {symbol}: computed quantity is 0")
                del self.state.pending[key]
                continue

            intent = TradeIntent(
                symbol=symbol,
                side=pending.side,
                quantity=qty,
                entry_price=pending.entry_price,
                stop_loss=pending.stop_loss,
                target=pending.target,
                strategy=pending.strategy,
                signal_time=pending.signal_time,
                signal_note=pending.signal_note,
            )
            if self.dry_run:
                logger.info(
                    "Dry-run futures: would place bracket order strategy=%s symbol=%s side=%s qty=%d entry=%.4f stop=%.4f target=%.4f",
                    intent.strategy,
                    intent.symbol,
                    intent.side,
                    intent.quantity,
                    intent.entry_price,
                    intent.stop_loss,
                    intent.target,
                )
                del self.state.pending[key]
                self.notifier.alert(
                    "\n".join(
                        [
                            f"Dry Run (No Order): {symbol}",
                            f"Strategy: {intent.strategy}",
                            f"Side: {intent.side}",
                            f"Qty: {qty}",
                            f"Planned Entry: {intent.entry_price:.2f}",
                            f"SL: {intent.stop_loss:.2f}",
                            f"Target: {intent.target:.2f}",
                        ]
                    )
                )
                continue

            # Buying power pre-check — skip if IBKR would reject due to insufficient funds.
            # Fail-open on exception so a transient account-summary error does not halt trading.
            required = qty * pending.entry_price
            try:
                bp = self.broker.buying_power()
                if self._debug_enabled():
                    logger.debug(
                        "Buying power check: symbol=%s qty=%d required=%.2f required_with_buffer=%.2f buying_power=%.2f",
                        symbol,
                        qty,
                        required,
                        required * 1.05,
                        bp,
                    )
                if bp < required * 1.05:
                    self.notifier.alert(
                        f"Skipped {symbol}: insufficient buying power "
                        f"(${bp:,.0f} available, ${required * 1.05:,.0f} required)"
                    )
                    if self.live_db is not None:
                        self.live_db.record_rejected_order(
                            symbol=symbol,
                            strategy=pending.strategy,
                            side=pending.side,
                            qty=qty,
                            planned_entry=pending.entry_price,
                            stop_loss=pending.stop_loss,
                            target=pending.target,
                            signal_time=pending.signal_time.isoformat(),
                            rejected_time=now.isoformat(),
                            reject_reason="insufficient_buying_power",
                        )
                    del self.state.pending[key]
                    continue
            except Exception as exc:
                logger.warning("Could not fetch buying power for %s: %s — proceeding", symbol, exc)

            order_id, order_ref = self.broker.place_entry_with_brackets(intent)
            if self._debug_enabled():
                logger.debug(
                    "Order placed with brackets: key=%s symbol=%s order_id=%r order_ref=%s",
                    key,
                    symbol,
                    order_id,
                    order_ref,
                )
            open_symbols.add(symbol)
            self.state.managed_keys.add(key)
            del self.state.pending[key]
            if self.live_db is not None:
                try:
                    parsed_order_id = int(order_id)
                except (TypeError, ValueError):
                    logger.warning("Skipping live order DB write for %s: non-numeric order id %r", symbol, order_id)
                else:
                    self.live_db.record_order_placement(
                        order_id=parsed_order_id,
                        symbol=symbol,
                        strategy=intent.strategy,
                        side=intent.side,
                        qty=qty,
                        signal_time=intent.signal_time.isoformat(),
                        placed_time=now.isoformat(),
                        planned_entry=float(intent.entry_price),
                        stop_loss=float(intent.stop_loss),
                        target=float(intent.target),
                        order_ref=order_ref,
                        blacklisted=False,
                    )
            self.notifier.alert(
                "\n".join(
                    [
                        f"Futures Order Placed: {symbol}",
                        f"Strategy: {intent.strategy}",
                        f"Side: {intent.side}",
                        f"Order Id: {order_id}",
                        f"Qty: {qty}",
                        f"Entry: MKT (planned {intent.entry_price:.2f})",
                        f"SL: {intent.stop_loss:.2f}",
                        f"Target: {intent.target:.2f}",
                    ]
                )
            )

    def _managed_strategy_for_symbol(self, symbol: str) -> str | None:
        suffix = f":{symbol}"
        for key in sorted(self.state.managed_keys):
            if key.endswith(suffix):
                return key[: -len(suffix)]
        return None

    def _close_orphaned_managed_positions(self):
        open_symbols = {p.symbol for p in self.broker.open_positions() if p.quantity != 0}
        open_order_symbols: set[str] = set()
        if hasattr(self.broker, "list_open_orders"):
            try:
                open_order_symbols = {
                    str(row.get("symbol"))
                    for row in self.broker.list_open_orders()
                    if row.get("symbol")
                }
            except Exception as exc:
                logger.warning("Could not inspect open orders while reconciling managed keys: %s", exc)

        retained: set[str] = set()
        orphaned: list[str] = []
        for key in self.state.managed_keys:
            symbol = key.split(":", 1)[1] if ":" in key else key
            if symbol in open_symbols or symbol in open_order_symbols:
                retained.add(key)
            else:
                orphaned.append(key)

        for key in orphaned:
            strategy = key.split(":", 1)[0] if ":" in key else ""
            symbol = key.split(":", 1)[1] if ":" in key else key
            row = self._latest_live_order_row(strategy=strategy, symbol=symbol)
            if row is None:
                continue
            if self._order_has_fill(order_ref=str(row.get("order_ref") or "")):
                continue
            rejected_at = self.clock.now().isoformat() if hasattr(self.clock, "now") else time.strftime("%Y-%m-%dT%H:%M:%S")
            if self.live_db is not None:
                self.live_db.record_rejected_order(
                    symbol=str(row["symbol"]),
                    strategy=str(row["strategy"]),
                    side=str(row["side"]),
                    qty=int(row["qty"]),
                    planned_entry=float(row["planned_entry"]),
                    stop_loss=float(row["stop_loss"]),
                    target=float(row["target"]),
                    signal_time=str(row["signal_time"]),
                    rejected_time=rejected_at,
                    reject_reason="ib_order_cancelled",
                )
            self.notifier.alert(
                "\n".join(
                    [
                        f"Rejected After Placement: {symbol}",
                        f"Strategy: {strategy}",
                        "Reason: IB order canceled or not accepted",
                        f"Order Ref: {row.get('order_ref', '')}",
                    ]
                )
            )
        self.state.managed_keys = retained
        self._reconcile_live_order_statuses()

    def _startup_fill_reconciliation(self) -> None:
        super()._startup_fill_reconciliation()
        self._reconcile_live_order_statuses()

    def _sync_live_fills(self) -> None:
        super()._sync_live_fills()
        self._reconcile_live_order_statuses()

    def _compute_trailing_stop(self, strategy_name: str, symbol: str, position_qty: int):
        strategy = next((s for s in self.strategies if s.name == strategy_name), None)
        if strategy is None:
            return None
        mode = getattr(strategy, "preferred_trailing_stop_mode", "none")
        if mode == "none":
            return None
        bar_size = _strategy_bar_size_minutes(strategy, self.settings.trade_bar_size_minutes)
        candles = self.broker.fetch_recent_candles(symbol, max(self.settings.lookback_bars, 60), bar_size_minutes=bar_size)
        if len(candles) < 25:
            return None
        closes = [float(c.close) for c in candles]
        side = "BUY" if position_qty > 0 else "SELL"
        if mode == "ema20":
            alpha = 2.0 / 21.0
            ema = closes[0]
            for value in closes[1:]:
                ema = (alpha * value) + ((1.0 - alpha) * ema)
            return float(ema), side
        if mode == "atr14_2x":
            trs = []
            for prev, curr in zip(candles[-15:-1], candles[-14:]):
                high = float(curr.high)
                low = float(curr.low)
                prev_close = float(prev.close)
                trs.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
            if not trs:
                return None
            atr = sum(trs) / float(len(trs))
            close = float(candles[-1].close)
            stop = close - (2.0 * atr) if side == "BUY" else close + (2.0 * atr)
            return stop, side
        return None

    def _manage_trailing_stops(self, now):
        broker = self.broker
        if not hasattr(broker, "update_stop_loss_for_symbol"):
            return
        try:
            positions = [p for p in broker.open_positions() if p.quantity != 0]
        except Exception as exc:
            logger.warning("Could not load futures positions for trailing stop management: %s", exc)
            return
        for position in positions:
            strategy_name = self._managed_strategy_for_symbol(position.symbol)
            if not strategy_name:
                if self._debug_enabled():
                    logger.debug("Trailing stop skip: symbol=%s reason=no_managed_strategy", position.symbol)
                continue
            trailing = self._compute_trailing_stop(strategy_name, position.symbol, position.quantity)
            if trailing is None:
                if self._debug_enabled():
                    logger.debug(
                        "Trailing stop skip: symbol=%s strategy=%s reason=no_trailing_value",
                        position.symbol,
                        strategy_name,
                    )
                continue
            proposed_stop, side = trailing
            current_stop = broker.current_stop_for_symbol(position.symbol) if hasattr(broker, "current_stop_for_symbol") else None
            if current_stop is None:
                if self._debug_enabled():
                    logger.debug(
                        "Trailing stop skip: symbol=%s strategy=%s reason=no_current_stop proposed=%.4f",
                        position.symbol,
                        strategy_name,
                        proposed_stop,
                    )
                continue
            tick = 0.25
            improved = proposed_stop > current_stop + tick if side == "BUY" else proposed_stop < current_stop - tick
            if not improved:
                if self._debug_enabled():
                    logger.debug(
                        "Trailing stop unchanged: symbol=%s strategy=%s side=%s current=%.4f proposed=%.4f",
                        position.symbol,
                        strategy_name,
                        side,
                        current_stop,
                        proposed_stop,
                    )
                continue
            try:
                broker.update_stop_loss_for_symbol(position.symbol, proposed_stop)
                logger.info(
                    "Trailing stop update [%s] %s strategy=%s side=%s old=%.4f new=%.4f",
                    now.strftime("%Y-%m-%d %H:%M:%S"),
                    position.symbol,
                    strategy_name,
                    side,
                    current_stop,
                    proposed_stop,
                )
            except Exception as exc:
                logger.warning("Trailing stop update failed for %s: %s", position.symbol, exc)

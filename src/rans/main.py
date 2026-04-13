from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path

from rans.adapters.ibkr import IbkrBroker
from rans.adapters.telegram import NullNotifier, TelegramNotifier
from rans.adapters.universe_constraints import ConstraintsUniverseProvider
from rans.config import settings
from rans.engine.readiness import check_startup_prerequisites, run_readiness_check_command
from rans.engine.runner import StrategyRunner
from rans.engine.state import JsonStateStore
from rans.live_constraints import load_live_trading_constraints
from rans.live_constraints import is_strategy_active
from rans.persistence.live_db import LiveTradeDb
from rans.strategies.factory import build_strategies
from rans.universe.scheduler import DailyUniverseRefreshScheduler
from rans.universe.updater import update_universe_file
from rans.utils.time_utils import TradingClock

logger = logging.getLogger(__name__)


def _debug_enabled() -> bool:
    raw = os.getenv("DEBUG", "")
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.DEBUG if _debug_enabled() else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    ib_level = logging.INFO if _debug_enabled() else logging.WARNING
    logging.getLogger("ib_insync.client").setLevel(ib_level)
    logging.getLogger("ib_insync.wrapper").setLevel(ib_level)
    logging.getLogger("ib_insync.ib").setLevel(ib_level)


def _print_table(headers: list[str], rows: list[list[str]]) -> None:
    if not rows:
        print("No rows.")
        return
    widths = [len(h) for h in headers]
    for row in rows:
        for idx, value in enumerate(row):
            widths[idx] = max(widths[idx], len(value))
    line = " | ".join(headers[idx].ljust(widths[idx]) for idx in range(len(headers)))
    sep = "-+-".join("-" * widths[idx] for idx in range(len(headers)))
    print(line)
    print(sep)
    for row in rows:
        print(" | ".join(row[idx].ljust(widths[idx]) for idx in range(len(headers))))


def _build_live_broker() -> IbkrBroker:
    return IbkrBroker(
        host=settings.ib_host,
        port=settings.ib_port,
        client_id=settings.ib_client_id,
        tz_name=settings.timezone,
        client_id_fallback_attempts=settings.ib_client_id_fallback_attempts,
        bar_size_minutes=settings.trade_bar_size_minutes,
        recent_history_duration=settings.trade_recent_history_duration,
        cache_enabled=settings.market_data_cache_enabled,
        cache_dir=settings.market_data_cache_dir,
        cache_ttl_seconds=settings.market_data_cache_ttl_seconds,
        pacing_delay_seconds=settings.ib_pacing_delay_seconds,
        reconnect_max_wait_seconds=settings.ib_reconnect_max_wait_seconds,
    )


def run_trading(*, dry_run: bool = False) -> None:
    broker = _build_live_broker()
    notifier = (
        TelegramNotifier(
            settings.telegram_bot_token,
            settings.telegram_chat_id,
            fallback_file=settings.alert_fallback_file,
        )
        if settings.telegram_bot_token and settings.telegram_chat_id
        else NullNotifier()
    )
    universe = ConstraintsUniverseProvider(Path(settings.live_constraints_file))
    symbols = universe.symbols()
    strategies = build_strategies(
        "all",
        rr_target=settings.rr_target,
        use_structure_break_filter=settings.use_structure_break_filter,
        structure_lookback_bars=settings.structure_lookback_bars,
        use_pivot_rejection_filter=settings.use_pivot_rejection_filter,
        min_signal_price=settings.min_signal_price,
        max_breakout_to_prev_range_multiple=settings.max_breakout_to_prev_range_multiple,
        master_consolidation_bars=settings.master_consolidation_bars,
        master_consolidation_wick_to_range_max=settings.master_consolidation_wick_to_range_max,
        master_breakout_to_consolidation_range_multiple=settings.master_breakout_to_consolidation_range_multiple,
        phase2_breakout_min_pct=settings.phase2_breakout_min_pct,
        phase2_retest_zone_pct=settings.phase2_retest_zone_pct,
        phase2_retest_max_bars=settings.phase2_retest_max_bars,
        phase2_min_retest_body_ratio=settings.phase2_min_retest_body_ratio,
        phase2_stop_buffer_pct=settings.phase2_stop_buffer_pct,
        phase2_max_stop_pct_hard=settings.phase2_max_stop_pct_hard,
        phase2_max_stop_atr_mult=settings.phase2_max_stop_atr_mult,
        phase2_max_rr_cap=settings.phase2_max_rr_cap,
        phase2_prev_day_range_min_mult=settings.phase2_prev_day_range_min_mult,
        phase2_prev_day_range_max_mult=settings.phase2_prev_day_range_max_mult,
        phase2_min_avg_dollar_volume_20d=settings.phase2_min_avg_dollar_volume_20d,
        phase2_max_signal_spread_pct=settings.phase2_max_signal_spread_pct,
        phase2_require_open_vs_prev_close_alignment=settings.phase2_require_open_vs_prev_close_alignment,
        phase2_no_entry_after_hour=settings.phase2_no_entry_after_hour,
        phase2_no_entry_after_minute=settings.phase2_no_entry_after_minute,
    )
    clock = TradingClock(settings.timezone)
    state = JsonStateStore(settings.live_state_file)
    live_db = LiveTradeDb(settings.live_trade_db_path)
    live_db.init()
    logger.info(
        "Live startup: dry_run=%s universe_symbols=%d strategies=%s",
        dry_run,
        len(symbols),
        ",".join(getattr(strategy, "name", type(strategy).__name__) for strategy in strategies),
    )
    logger.info(
        "Live scan cadence: waits for market session and %sm bar-close windows; no output between ticks is normal.",
        settings.trade_bar_size_minutes,
    )
    if _debug_enabled():
        logger.debug(
            "Debug startup config: ib_host=%s ib_port=%s client_id=%s timezone=%s constraints=%s state=%s live_db=%s symbols=%d",
            settings.ib_host,
            settings.ib_port,
            settings.ib_client_id,
            settings.timezone,
            settings.live_constraints_file,
            settings.live_state_file,
            settings.live_trade_db_path,
            len(symbols),
        )
        logger.debug(
            "Debug runtime flags: dry_run=%s rr_target=%.2f lookback_bars=%d bar_size=%d no_entry_before=%02d:%02d cutoff=%02d:%02d force_exit=%02d:%02d",
            dry_run,
            settings.rr_target,
            settings.lookback_bars,
            settings.trade_bar_size_minutes,
            settings.no_entry_before_hour,
            settings.no_entry_before_minute,
            settings.ignore_new_entries_after_hour,
            settings.ignore_new_entries_after_minute,
            settings.force_exit_hour,
            settings.force_exit_minute,
        )
    check_startup_prerequisites(
        ib_host=settings.ib_host,
        ib_port=settings.ib_port,
        ib_client_id=settings.ib_client_id,
        ib_reconnect_max_wait_seconds=settings.ib_reconnect_max_wait_seconds,
        constraints_file=Path(settings.live_constraints_file),
        state_file=Path(settings.live_state_file),
        telegram_bot_token=settings.telegram_bot_token,
        telegram_chat_id=settings.telegram_chat_id,
    )
    runner = StrategyRunner(
        settings=settings,
        broker=broker,
        notifier=notifier,
        universe=universe,
        strategies=strategies,
        clock=clock,
        state=state,
        live_db=live_db,
        dry_run=dry_run,
    )
    runner.run_forever()


def run_universe_update(
    include_sp500: bool,
    include_nasdaq: bool,
    include_nasdaq100: bool,
    nasdaq_common_only: bool,
    incremental: bool,
) -> None:
    result = update_universe_file(
        output_file=settings.symbols_file,
        include_sp500=include_sp500,
        include_nasdaq=include_nasdaq,
        include_nasdaq100=include_nasdaq100,
        nasdaq_common_only=nasdaq_common_only,
        incremental=incremental,
    )
    print(f"Universe output file: {result.output_file}")
    print(f"S&P500 symbols fetched: {result.sp500_count}")
    print(f"NASDAQ symbols fetched: {result.nasdaq_count}")
    print(f"NASDAQ common-only filter: {nasdaq_common_only}")
    print(f"NASDAQ-100 symbols fetched: {result.nasdaq100_count}")
    print(f"Previous total symbols: {result.previous_total_symbols}")
    print(f"Current total symbols: {result.total_symbols}")
    print(f"Changed: {result.changed}")
    print(f"Wrote file: {result.wrote_file}")
    print(f"Added ({len(result.diff.added)}): {', '.join(result.diff.added[:20])}")
    print(f"Removed ({len(result.diff.removed)}): {', '.join(result.diff.removed[:20])}")


def run_universe_scheduler(
    include_sp500: bool,
    include_nasdaq: bool,
    include_nasdaq100: bool,
    nasdaq_common_only: bool,
    incremental: bool,
) -> None:
    scheduler = DailyUniverseRefreshScheduler(
        timezone=settings.timezone,
        refresh_hour=settings.universe_refresh_hour,
        refresh_minute=settings.universe_refresh_minute,
        poll_seconds=settings.universe_scheduler_poll_seconds,
        state_file=settings.universe_scheduler_state_file,
        symbols_file=settings.symbols_file,
        include_sp500=include_sp500,
        include_nasdaq=include_nasdaq,
        include_nasdaq100=include_nasdaq100,
        nasdaq_common_only=nasdaq_common_only,
        incremental=incremental,
    )
    scheduler.run_forever()


def run_list_orders() -> None:
    broker = _build_live_broker()
    orders = broker.list_open_orders()
    if not orders:
        print("No open orders.")
        return
    _print_table(
        headers=["Order ID", "Symbol", "Action", "Type", "Qty", "Limit", "Stop", "Status", "Order Ref"],
        rows=[
            [
                str(order["order_id"]),
                str(order["symbol"]),
                str(order["action"]),
                str(order["order_type"]),
                str(order["quantity"]),
                "" if order["limit_price"] is None else f'{order["limit_price"]:.4f}',
                "" if order["stop_price"] is None else f'{order["stop_price"]:.4f}',
                str(order["status"]),
                str(order.get("order_ref", "") or ""),
            ]
            for order in orders
        ],
    )


def run_list_positions() -> None:
    broker = _build_live_broker()
    positions = broker.list_positions_detailed()
    if not positions:
        print("No open positions.")
        return
    _print_table(
        headers=["Symbol", "Qty", "Opened At (ET)", "Entry", "SL", "Target", "Current", "Unrealized P&L", "Strategy Tags"],
        rows=[
            [
                str(position["symbol"]),
                str(position["quantity"]),
                position["opened_at"].strftime("%Y-%m-%d %H:%M:%S %Z") if position["opened_at"] else "N/A",
                f'{position["entry_price"]:.4f}',
                "N/A" if position["stop_loss"] is None else f'{position["stop_loss"]:.4f}',
                "N/A" if position["target"] is None else f'{position["target"]:.4f}',
                f'{position["current_price"]:.4f}',
                f'{position["unrealized_pnl"]:.2f}',
                str(position.get("strategy_tags", "") or "N/A"),
            ]
            for position in positions
        ],
    )


def run_trade_constraints_check() -> None:
    path = Path(settings.live_constraints_file)
    if not path.exists():
        raise FileNotFoundError(f"Constraints file not found: {path}")
    constraints = load_live_trading_constraints(path)
    print(f"Constraints file: {path.resolve()}")
    print(f"Deleted strategies: {len(constraints.deleted_strategies)}")
    print(f"Whitelisted strategies: {len(constraints.strategy_whitelists)}")
    active_count = sum(1 for s in constraints.strategy_statuses.values() if str(s).upper() == "ACTIVE")
    suspended_count = sum(1 for s in constraints.strategy_statuses.values() if str(s).upper() == "SUSPENDED")
    print(f"Strategy status map: total={len(constraints.strategy_statuses)} active={active_count} suspended={suspended_count}")
    print(f"Time-filtered strategies: {len(constraints.time_filters)}")
    print(
        "Global gates: "
        f"min_stop_loss_pct={constraints.min_stop_loss_pct:.2f}, "
        f"min_entry_price={constraints.min_entry_price:.2f}, "
        f"max_open_positions={constraints.max_open_positions}"
    )
    print("\nStrategy summary:")
    names = sorted(set(constraints.strategy_whitelists.keys()) | set(constraints.time_filters.keys()))
    for name in names:
        whitelist = constraints.strategy_whitelists.get(name, set())
        status = constraints.strategy_statuses.get(name, "UNKNOWN")
        time_filter = constraints.time_filters.get(name)
        allowed_slots = len(time_filter.allowed_slots) if time_filter is not None else 0
        print(
            f"- {name}: status={status}, whitelist={len(whitelist)}, allowed_time_slots={allowed_slots}"
        )


def run_live_universe(show_symbols: bool) -> None:
    path = Path(settings.live_constraints_file)
    constraints = load_live_trading_constraints(path)
    active_rows: list[list[str]] = []
    universe: set[str] = set()
    for strategy_name, whitelist in sorted(constraints.strategy_whitelists.items()):
        if not is_strategy_active(constraints, strategy_name):
            continue
        symbols = sorted(whitelist)
        universe.update(symbols)
        preview = ", ".join(symbols[:12])
        if len(symbols) > 12:
            preview += ", ..."
        active_rows.append([strategy_name, str(len(symbols)), preview])
    print(f"Constraints file: {path}")
    print(f"Active strategies: {len(active_rows)}")
    print(f"Unique scan symbols: {len(universe)}")
    print()
    _print_table(["Strategy", "Symbols", "Preview"], active_rows)
    if show_symbols:
        print("\nScan symbol union:")
        print(", ".join(sorted(universe)))


def run_dashboard(host: str, port: int) -> None:
    from rans.live_dashboard.app import create_live_dashboard_app
    import uvicorn

    uvicorn.run(create_live_dashboard_app(), host=host, port=port, log_level="info")


def main() -> None:
    setup_logging()
    parser = argparse.ArgumentParser(description="RANS2025 live trading CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    trade = sub.add_parser("trade", help="Run live/paper trading loop")
    trade.add_argument("--dry-run", action="store_true", help="Evaluate signals but do not place orders")

    update = sub.add_parser("update-universe", help="Fetch and refresh symbol universe")
    update.add_argument("--sp500-only", action="store_true")
    update.add_argument("--nasdaq-only", action="store_true")
    update.add_argument("--use-nasdaq100", action="store_true")
    update.add_argument("--nasdaq100-only", action="store_true")
    update.add_argument("--incremental", action="store_true")

    schedule = sub.add_parser("schedule-universe-refresh", help="Run daily universe refresh scheduler")
    schedule.add_argument("--sp500-only", action="store_true")
    schedule.add_argument("--nasdaq-only", action="store_true")
    schedule.add_argument("--use-nasdaq100", action="store_true")
    schedule.add_argument("--nasdaq100-only", action="store_true")
    schedule.add_argument("--incremental", action="store_true")

    sub.add_parser("list-orders", help="List current open orders from IBKR")
    sub.add_parser("list-positions", help="List current open positions from IBKR")
    live_universe = sub.add_parser("live-universe", help="Show symbols derived from active strategy whitelists")
    live_universe.add_argument("--show-symbols", action="store_true", help="Print the full union of scan symbols")
    dashboard = sub.add_parser("dashboard", help="Run live-only web dashboard")
    dashboard.add_argument("--host", default="127.0.0.1")
    dashboard.add_argument("--port", type=int, default=8080)
    sub.add_parser("trade-constraints-check", help="Print parsed live trading constraints startup summary")
    sub.add_parser("readiness-check", help="Run pre-market readiness checks (exit 0 = ok, 1 = failure)")

    args = parser.parse_args()
    command = args.command

    if command == "trade":
        run_trading(dry_run=bool(args.dry_run))
        return
    if command in {"update-universe", "schedule-universe-refresh"}:
        sp500_only = bool(getattr(args, "sp500_only", False))
        nasdaq_only = bool(getattr(args, "nasdaq_only", False))
        nasdaq100_only = bool(getattr(args, "nasdaq100_only", False))
        include_sp500 = True
        include_nasdaq = True
        include_nasdaq100 = bool(getattr(args, "use_nasdaq100", False))
        if sp500_only:
            include_sp500 = True
            include_nasdaq = False
            include_nasdaq100 = False
        elif nasdaq_only:
            include_sp500 = False
            include_nasdaq = True
            include_nasdaq100 = False
        elif nasdaq100_only:
            include_sp500 = False
            include_nasdaq = False
            include_nasdaq100 = True
        if command == "update-universe":
            run_universe_update(
                include_sp500=include_sp500,
                include_nasdaq=include_nasdaq,
                include_nasdaq100=include_nasdaq100,
                nasdaq_common_only=not include_nasdaq100,
                incremental=bool(args.incremental),
            )
        else:
            run_universe_scheduler(
                include_sp500=include_sp500,
                include_nasdaq=include_nasdaq,
                include_nasdaq100=include_nasdaq100,
                nasdaq_common_only=not include_nasdaq100,
                incremental=bool(args.incremental),
            )
        return
    if command == "list-orders":
        run_list_orders()
        return
    if command == "list-positions":
        run_list_positions()
        return
    if command == "live-universe":
        run_live_universe(show_symbols=bool(args.show_symbols))
        return
    if command == "dashboard":
        run_dashboard(host=args.host, port=args.port)
        return
    if command == "trade-constraints-check":
        run_trade_constraints_check()
        return
    if command == "readiness-check":
        run_readiness_check_command()
        return
    raise ValueError(f"Unsupported command: {command}")


if __name__ == "__main__":
    main()

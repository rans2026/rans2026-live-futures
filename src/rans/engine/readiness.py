"""Pre-market readiness check for the RANS2025 live trading engine.

Verifies that all dependencies are healthy before the session starts.
Designed to be run at startup (`python -m rans.main readiness-check`)
and also called automatically inside `run_trading()`.

P0 checks (block startup on failure):
  - IBKR connection reachable
  - Constraints file valid and has at least one ACTIVE strategy

Advisory checks (warn but don't block):
  - State file readable (absent is OK — new session)
  - Telegram reachable (alerts fall back to file log on failure)
"""
from __future__ import annotations

import logging
import sys
from dataclasses import dataclass, field
from pathlib import Path

from rans.adapters.ibkr import IbkrBroker
from rans.adapters.telegram import TelegramNotifier
from rans.live_constraints import is_strategy_active, load_live_trading_constraints

logger = logging.getLogger(__name__)

PASS = "PASS"
FAIL = "FAIL"
WARN = "WARN"


@dataclass
class CheckResult:
    name: str
    status: str      # PASS | FAIL | WARN
    detail: str
    is_critical: bool = True


@dataclass
class ReadinessReport:
    checks: list[CheckResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True when no critical check failed."""
        return all(c.status != FAIL for c in self.checks if c.is_critical)

    def print(self) -> None:
        width = max((len(c.name) for c in self.checks), default=10) + 2
        for c in self.checks:
            icon = {"PASS": "✓", "FAIL": "✗", "WARN": "!"}.get(c.status, "?")
            label = "P0" if c.is_critical else "  "
            print(f"  [{icon}] [{label}] {c.name:<{width}} {c.detail}")
        print()
        if self.ok:
            print("  Readiness: OK — all critical checks passed.")
        else:
            failed = [c.name for c in self.checks if c.status == FAIL and c.is_critical]
            print(f"  Readiness: FAIL — {len(failed)} critical check(s) failed: {', '.join(failed)}")


def run_readiness_checks(
    *,
    ib_host: str,
    ib_port: int,
    ib_client_id: int,
    ib_reconnect_max_wait_seconds: int,
    constraints_file: Path,
    state_file: Path,
    telegram_bot_token: str,
    telegram_chat_id: str,
) -> ReadinessReport:
    """Run all readiness checks and return the report. Does not exit."""
    report = ReadinessReport()

    # ------------------------------------------------------------------
    # [P0] IBKR connection
    # ------------------------------------------------------------------
    try:
        broker = IbkrBroker(
            host=ib_host,
            port=ib_port,
            client_id=ib_client_id,
            tz_name="America/New_York",
            reconnect_max_wait_seconds=ib_reconnect_max_wait_seconds,
        )
        broker._ensure_connected()
        equity = broker.account_equity()
        try:
            broker.ib.disconnect()
        except Exception:
            pass
        report.checks.append(CheckResult(
            name="IBKR connection",
            status=PASS,
            detail=f"Connected — equity ${equity:,.0f}",
            is_critical=True,
        ))
    except Exception as exc:
        report.checks.append(CheckResult(
            name="IBKR connection",
            status=FAIL,
            detail=f"Cannot connect to TWS/IB Gateway at {ib_host}:{ib_port} — {exc}",
            is_critical=True,
        ))

    # ------------------------------------------------------------------
    # [P0] Constraints file
    # ------------------------------------------------------------------
    try:
        if not constraints_file.exists():
            raise FileNotFoundError(f"File not found: {constraints_file}")
        constraints = load_live_trading_constraints(constraints_file)
        active_count = sum(
            1 for s in constraints.strategy_statuses
            if is_strategy_active(constraints, s)
        )
        if active_count == 0:
            report.checks.append(CheckResult(
                name="Constraints file",
                status=FAIL,
                detail=f"{constraints_file} loaded but no ACTIVE strategies found",
                is_critical=True,
            ))
        else:
            report.checks.append(CheckResult(
                name="Constraints file",
                status=PASS,
                detail=f"{constraints_file} — {active_count} ACTIVE strategy/strategies",
                is_critical=True,
            ))
    except Exception as exc:
        report.checks.append(CheckResult(
            name="Constraints file",
            status=FAIL,
            detail=str(exc),
            is_critical=True,
        ))

    # ------------------------------------------------------------------
    # [advisory] State file
    # ------------------------------------------------------------------
    if not state_file.exists():
        report.checks.append(CheckResult(
            name="State file",
            status=PASS,
            detail="Not present — fresh session (OK)",
            is_critical=False,
        ))
    else:
        try:
            import json
            data = json.loads(state_file.read_text(encoding="utf-8"))
            pending = len(data.get("pending", {}))
            managed = len(data.get("managed_keys", []))
            report.checks.append(CheckResult(
                name="State file",
                status=WARN if (pending or managed) else PASS,
                detail=f"Readable — {pending} pending, {managed} managed keys"
                       + (" (positions carried over from previous session)" if managed else ""),
                is_critical=False,
            ))
        except Exception as exc:
            report.checks.append(CheckResult(
                name="State file",
                status=WARN,
                detail=f"Could not parse state file — {exc}",
                is_critical=False,
            ))

    # ------------------------------------------------------------------
    # [advisory] Telegram ping
    # ------------------------------------------------------------------
    if not telegram_bot_token or not telegram_chat_id:
        report.checks.append(CheckResult(
            name="Telegram",
            status=WARN,
            detail="Not configured (TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID missing)",
            is_critical=False,
        ))
    else:
        try:
            notifier = TelegramNotifier(telegram_bot_token, telegram_chat_id)
            reachable = notifier.ping()
            report.checks.append(CheckResult(
                name="Telegram",
                status=PASS if reachable else WARN,
                detail="Reachable — startup ping sent" if reachable
                       else "Unreachable — alerts will use fallback log",
                is_critical=False,
            ))
        except Exception as exc:
            report.checks.append(CheckResult(
                name="Telegram",
                status=WARN,
                detail=f"Ping failed — {exc}",
                is_critical=False,
            ))

    return report


def run_readiness_check_command() -> None:
    """CLI entry point: prints the report and exits with 0 (ok) or 1 (critical failure)."""
    from rans.config import settings
    print("\nRANS2025 Pre-Market Readiness Check")
    print("=" * 42)
    report = run_readiness_checks(
        ib_host=settings.ib_host,
        ib_port=settings.ib_port,
        ib_client_id=settings.ib_client_id,
        ib_reconnect_max_wait_seconds=settings.ib_reconnect_max_wait_seconds,
        constraints_file=Path(settings.live_constraints_file),
        state_file=Path(settings.live_state_file),
        telegram_bot_token=settings.telegram_bot_token,
        telegram_chat_id=settings.telegram_chat_id,
    )
    report.print()
    sys.exit(0 if report.ok else 1)


def check_startup_prerequisites(
    *,
    ib_host: str,
    ib_port: int,
    ib_client_id: int,
    ib_reconnect_max_wait_seconds: int,
    constraints_file: Path,
    state_file: Path,
    telegram_bot_token: str,
    telegram_chat_id: str,
) -> None:
    """Run critical checks at trading startup. Raises SystemExit on P0 failure."""
    logger.info("Running pre-market readiness checks...")
    report = run_readiness_checks(
        ib_host=ib_host,
        ib_port=ib_port,
        ib_client_id=ib_client_id,
        ib_reconnect_max_wait_seconds=ib_reconnect_max_wait_seconds,
        constraints_file=constraints_file,
        state_file=state_file,
        telegram_bot_token=telegram_bot_token,
        telegram_chat_id=telegram_chat_id,
    )
    for c in report.checks:
        if c.status == PASS:
            logger.info("Readiness [%s] %s: %s", c.status, c.name, c.detail)
        elif c.status == WARN:
            logger.warning("Readiness [%s] %s: %s", c.status, c.name, c.detail)
        else:
            logger.error("Readiness [%s] %s: %s", c.status, c.name, c.detail)

    if not report.ok:
        failed = [c.name for c in report.checks if c.status == FAIL and c.is_critical]
        logger.critical(
            "Startup aborted — critical readiness checks failed: %s", ", ".join(failed)
        )
        sys.exit(1)

    logger.info("All critical readiness checks passed — starting trading session.")

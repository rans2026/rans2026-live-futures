from __future__ import annotations

import logging
from pathlib import Path

from rans.core.interfaces import UniverseProvider
from rans.live_constraints import is_strategy_active, load_live_trading_constraints

logger = logging.getLogger(__name__)


class ConstraintsUniverseProvider(UniverseProvider):
    """Universe derived from the union of all ACTIVE strategy whitelists.

    Reads the live TRADING_CONSTRAINTS.md at each call to `symbols()` so
    updates to the constraints file take effect without a restart. Only
    symbols from strategies whose status is ACTIVE are included.
    """

    def __init__(self, constraints_file: Path) -> None:
        self.constraints_file = constraints_file

    def symbols(self) -> list[str]:
        if not self.constraints_file.exists():
            logger.error(
                "Constraints file not found: %s — returning empty universe",
                self.constraints_file,
            )
            return []
        try:
            constraints = load_live_trading_constraints(self.constraints_file)
        except Exception as exc:
            logger.error("Failed to parse constraints file: %s", exc)
            return []

        universe: set[str] = set()
        for strategy_name, whitelist in constraints.strategy_whitelists.items():
            if is_strategy_active(constraints, strategy_name):
                universe.update(whitelist)

        symbols = sorted(universe)
        logger.info(
            "Live universe: %d unique symbols across %d ACTIVE strategies",
            len(symbols),
            sum(1 for s in constraints.strategy_statuses if is_strategy_active(constraints, s)),
        )
        return symbols

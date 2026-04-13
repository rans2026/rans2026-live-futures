"""Tests for ConstraintsUniverseProvider.

The live universe must be exactly the union of whitelisted symbols
across all ACTIVE strategies — nothing more, nothing less.
"""
from __future__ import annotations

from pathlib import Path

from rans.adapters.universe_constraints import ConstraintsUniverseProvider


FENCE = "```"


def _write_constraints(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")


def _minimal_constraints(active_wl: dict[str, list[str]],
                          suspended: list[str] | None = None) -> str:
    """Build a minimal TRADING_CONSTRAINTS.md with given strategy→symbols mapping."""
    suspended = suspended or []
    lines = ["# Test Constraints\n\n## 2. STRATEGY WHITELIST\n"]
    lines.append(f"{FENCE}yaml\nstrategy_whitelists:\n")
    for strat, symbols in active_wl.items():
        lines.append(f"  {strat}:\n    status: ACTIVE\n    whitelist:\n")
        for sym in symbols:
            lines.append(f"      - {sym}\n")
    for strat in suspended:
        lines.append(f"  {strat}:\n    status: SUSPENDED\n    whitelist: []\n")
    lines.append(f"{FENCE}\n\n## 3. TIME-OF-DAY FILTERS\n")
    lines.append(f"{FENCE}yaml\ntime_filters: {{}}\n{FENCE}\n")
    lines.append(f"\n## 3b. DELETED STRATEGIES\n{FENCE}yaml\ndeleted_strategies: []\n{FENCE}\n")
    return "".join(lines)


def test_returns_union_of_active_whitelists(tmp_path):
    """Symbols from all ACTIVE strategies are returned, deduplicated."""
    cf = tmp_path / "constraints.md"
    _write_constraints(cf, _minimal_constraints({
        "strat_a": ["AAPL", "MSFT"],
        "strat_b": ["TSLA", "MSFT"],   # MSFT appears in both
    }))
    provider = ConstraintsUniverseProvider(cf)
    assert set(provider.symbols()) == {"AAPL", "MSFT", "TSLA"}


def test_suspended_strategy_symbols_excluded(tmp_path):
    """Symbols from SUSPENDED strategies do not appear in the live universe."""
    cf = tmp_path / "constraints.md"
    _write_constraints(cf, _minimal_constraints(
        active_wl={"strat_a": ["AAPL"]},
        suspended=["strat_b"],
    ))
    provider = ConstraintsUniverseProvider(cf)
    assert provider.symbols() == ["AAPL"]


def test_symbols_are_sorted(tmp_path):
    """Output is alphabetically sorted for stable scan ordering."""
    cf = tmp_path / "constraints.md"
    _write_constraints(cf, _minimal_constraints({
        "strat_a": ["TSLA", "AAPL", "MSFT"],
    }))
    provider = ConstraintsUniverseProvider(cf)
    assert provider.symbols() == ["AAPL", "MSFT", "TSLA"]


def test_missing_constraints_file_returns_empty(tmp_path):
    """If the constraints file doesn't exist, return empty list (don't crash)."""
    provider = ConstraintsUniverseProvider(tmp_path / "nonexistent.md")
    assert provider.symbols() == []


def test_no_active_strategies_returns_empty(tmp_path):
    """All strategies suspended → empty universe."""
    cf = tmp_path / "constraints.md"
    _write_constraints(cf, _minimal_constraints(
        active_wl={},
        suspended=["strat_a"],
    ))
    provider = ConstraintsUniverseProvider(cf)
    assert provider.symbols() == []


def test_uses_actual_constraints_file(tmp_path):
    """Smoke test against the real project constraints file if it exists."""
    real = Path("config/TRADING_CONSTRAINTS.md")
    if not real.exists():
        return  # skip if not present
    provider = ConstraintsUniverseProvider(real)
    syms = provider.symbols()
    assert syms, "Expected at least one live symbol from active strategies"
    assert all(s == s.upper() for s in syms), "All symbols should be uppercase"
    assert set(syms).issubset({"MES", "MNQ"}), "Live futures constraints should only expose supported futures symbols"

from __future__ import annotations

from datetime import datetime

from rans.strategies import futures_selected as mod


def _ts(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 4, 13, hour, minute)


def test_camarilla_squeeze_reversal_starts_at_10am():
    assert mod._passes_selected_strategy_gate("camarilla_squeeze_reversal", "MES", _ts(9, 59)) is False
    assert mod._passes_selected_strategy_gate("camarilla_squeeze_reversal", "MES", _ts(10, 0)) is True


def test_pivot_rejection_stops_at_noon():
    assert mod._passes_selected_strategy_gate("pivot_rejection", "MES", _ts(11, 59)) is True
    assert mod._passes_selected_strategy_gate("pivot_rejection", "MES", _ts(12, 0)) is False


def test_fair_value_gap_stops_at_noon():
    assert mod._passes_selected_strategy_gate("fair_value_gap", "MNQ", _ts(11, 59)) is True
    assert mod._passes_selected_strategy_gate("fair_value_gap", "MNQ", _ts(12, 0)) is False


def test_gap_fill_only_before_10am():
    assert mod._passes_selected_strategy_gate("gap_fill", "MNQ", _ts(9, 59)) is True
    assert mod._passes_selected_strategy_gate("gap_fill", "MNQ", _ts(10, 0)) is False


def test_fvg_retrace_only_for_mnq_and_after_10am():
    assert mod._passes_selected_strategy_gate("fvg_retrace", "MNQ", _ts(9, 59)) is False
    assert mod._passes_selected_strategy_gate("fvg_retrace", "MES", _ts(10, 30)) is False
    assert mod._passes_selected_strategy_gate("fvg_retrace", "MNQ", _ts(10, 0)) is True


def test_pdh_pdl_break_retest_only_for_mnq():
    assert mod._passes_selected_strategy_gate("pdh_pdl_break_retest", "MES", _ts(10, 30)) is False
    assert mod._passes_selected_strategy_gate("pdh_pdl_break_retest", "MNQ", _ts(10, 30)) is True


def test_classic_pivot_bounce_only_for_mes_and_after_10am():
    assert mod._passes_selected_strategy_gate("classic_pivot_bounce", "MNQ", _ts(10, 30)) is False
    assert mod._passes_selected_strategy_gate("classic_pivot_bounce", "MES", _ts(9, 59)) is False
    assert mod._passes_selected_strategy_gate("classic_pivot_bounce", "MES", _ts(10, 0)) is True

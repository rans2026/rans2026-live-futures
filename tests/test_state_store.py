"""Tests for JsonStateStore atomic write and backup recovery (G-06)."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from rans.engine.state import JsonStateStore, PendingEntry


def _make_entry(symbol: str = "AAPL") -> PendingEntry:
    now = datetime(2026, 4, 7, 10, 0, 0)
    return PendingEntry(
        key=f"Strategy:{symbol}",
        symbol=symbol,
        side="BUY",
        execute_at=now,
        entry_price=180.0,
        stop_loss=177.0,
        target=186.0,
        strategy="15m_pdh_pdl_break_retest",
        signal_time=now,
        signal_note="SPYMovePct=0.003|StockVsEMA20=ABOVE",
    )


# ---------------------------------------------------------------------------
# Round-trip
# ---------------------------------------------------------------------------

def test_save_and_load_round_trip(tmp_path: Path) -> None:
    store = JsonStateStore(tmp_path / "state.json")
    store.managed_keys = {"Strategy:AAPL", "Strategy:MSFT"}
    store.pending["Strategy:GOOGL"] = _make_entry("GOOGL")
    store.save()

    store2 = JsonStateStore(tmp_path / "state.json")
    store2.load()

    assert store2.managed_keys == {"Strategy:AAPL", "Strategy:MSFT"}
    assert "Strategy:GOOGL" in store2.pending
    entry = store2.pending["Strategy:GOOGL"]
    assert entry.symbol == "GOOGL"
    assert entry.entry_price == 180.0
    assert entry.stop_loss == 177.0


# ---------------------------------------------------------------------------
# Atomic write: .tmp file is cleaned up, primary file is valid after save
# ---------------------------------------------------------------------------

def test_save_leaves_no_tmp_file(tmp_path: Path) -> None:
    store = JsonStateStore(tmp_path / "state.json")
    store.managed_keys = {"Strategy:AAPL"}
    store.save()

    assert not (tmp_path / "state.json.tmp").exists()
    assert (tmp_path / "state.json").exists()


def test_save_writes_backup_file(tmp_path: Path) -> None:
    store = JsonStateStore(tmp_path / "state.json")
    store.managed_keys = {"Strategy:TSLA"}
    store.save()

    assert (tmp_path / "state.json.bak").exists()
    bak = json.loads((tmp_path / "state.json.bak").read_text())
    assert "Strategy:TSLA" in bak["managed_keys"]


# ---------------------------------------------------------------------------
# Recovery: corrupt primary → fall back to .bak
# ---------------------------------------------------------------------------

def test_load_recovers_from_backup_when_primary_corrupt(tmp_path: Path, caplog) -> None:
    # First save a good state so .bak is created
    store = JsonStateStore(tmp_path / "state.json")
    store.managed_keys = {"Strategy:AAPL"}
    store.pending["Strategy:AAPL"] = _make_entry("AAPL")
    store.save()

    # Now corrupt the primary file
    (tmp_path / "state.json").write_text("{invalid json{{", encoding="utf-8")

    store2 = JsonStateStore(tmp_path / "state.json")
    import logging
    with caplog.at_level(logging.WARNING):
        store2.load()

    assert "Strategy:AAPL" in store2.managed_keys
    assert "Strategy:AAPL" in store2.pending
    assert "backup" in caplog.text


def test_load_recovers_from_backup_when_primary_missing(tmp_path: Path, caplog) -> None:
    state_path = tmp_path / "state.json"
    bak_path = tmp_path / "state.json.bak"

    # Write a valid backup directly (simulates crash before primary was written)
    good_payload = {
        "managed_keys": ["Strategy:MSFT"],
        "pending": {},
    }
    bak_path.write_text(json.dumps(good_payload), encoding="utf-8")

    store = JsonStateStore(state_path)
    import logging
    with caplog.at_level(logging.WARNING):
        store.load()

    assert "Strategy:MSFT" in store.managed_keys
    assert "backup" in caplog.text


# ---------------------------------------------------------------------------
# Load on fresh install (no files) is a no-op
# ---------------------------------------------------------------------------

def test_load_empty_when_no_files(tmp_path: Path) -> None:
    store = JsonStateStore(tmp_path / "state.json")
    store.load()

    assert store.managed_keys == set()
    assert store.pending == {}


# ---------------------------------------------------------------------------
# Multiple saves update both primary and backup consistently
# ---------------------------------------------------------------------------

def test_successive_saves_keep_backup_in_sync(tmp_path: Path) -> None:
    store = JsonStateStore(tmp_path / "state.json")
    store.managed_keys = {"Strategy:AAPL"}
    store.save()

    store.managed_keys.add("Strategy:MSFT")
    store.save()

    bak = json.loads((tmp_path / "state.json.bak").read_text())
    assert "Strategy:MSFT" in bak["managed_keys"]
    assert "Strategy:AAPL" in bak["managed_keys"]

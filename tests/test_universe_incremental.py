from pathlib import Path

from rans.universe.updater import update_universe_file, write_symbols_file


def test_incremental_update_no_changes_does_not_rewrite(tmp_path, monkeypatch):
    output = tmp_path / "universe.txt"
    write_symbols_file(output, ["AAPL", "MSFT"])

    monkeypatch.setattr("rans.universe.updater.fetch_sp500_symbols", lambda: ["AAPL"])
    monkeypatch.setattr("rans.universe.updater.fetch_nasdaq_symbols", lambda **_kwargs: ["MSFT"])

    result = update_universe_file(
        output_file=output,
        include_sp500=True,
        include_nasdaq=True,
        incremental=True,
    )

    assert result.changed is False
    assert result.wrote_file is False
    assert result.diff.added == []
    assert result.diff.removed == []


def test_incremental_update_reports_add_remove(tmp_path, monkeypatch):
    output = tmp_path / "universe.txt"
    write_symbols_file(output, ["AAPL", "TSLA"])

    monkeypatch.setattr("rans.universe.updater.fetch_sp500_symbols", lambda: ["AAPL", "MSFT"])
    monkeypatch.setattr("rans.universe.updater.fetch_nasdaq_symbols", lambda **_kwargs: [])

    result = update_universe_file(
        output_file=output,
        include_sp500=True,
        include_nasdaq=False,
        incremental=True,
    )

    assert result.changed is True
    assert result.wrote_file is True
    assert result.diff.added == ["MSFT"]
    assert result.diff.removed == ["TSLA"]
    assert result.total_symbols == 2

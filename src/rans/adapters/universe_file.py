from __future__ import annotations

from pathlib import Path

from rans.core.interfaces import UniverseProvider


class FileUniverseProvider(UniverseProvider):
    def __init__(self, symbols_file: Path) -> None:
        self.symbols_file = symbols_file

    def symbols(self) -> list[str]:
        if not self.symbols_file.exists():
            return []
        symbols: list[str] = []
        with self.symbols_file.open("r", encoding="utf-8") as f:
            for line in f:
                s = line.strip().upper()
                if s and not s.startswith("#"):
                    symbols.append(s)
        return sorted(set(symbols))

#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests


NASDAQ_SCREENER_URL = "https://api.nasdaq.com/api/screener/stocks?tableonly=true&download=true&exchange=nasdaq"
NASDAQ_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.nasdaq.com/",
    "Origin": "https://www.nasdaq.com",
}


@dataclass(frozen=True)
class SymbolMeta:
    symbol: str
    sector: str | None
    market_cap: float | None


def _read_symbols(path: Path) -> list[str]:
    out: list[str] = []
    if not path.exists():
        return out
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            s = line.strip().upper()
            if not s or s.startswith("#"):
                continue
            out.append(s)
    return sorted(set(out))


def _parse_market_cap(value: Any) -> float | None:
    if value is None:
        return None
    s = str(value).strip().replace(",", "").replace("$", "")
    if not s:
        return None
    mult = 1.0
    if s[-1] in {"K", "M", "B", "T"}:
        suffix = s[-1]
        s = s[:-1]
        mult = {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}[suffix]
    try:
        return float(s) * mult
    except Exception:
        return None


def _fetch_nasdaq_screener(timeout: int = 30) -> dict[str, SymbolMeta]:
    try:
        r = requests.get(NASDAQ_SCREENER_URL, timeout=timeout, headers=NASDAQ_HEADERS)
        if r.status_code != 200:
            return {}
        payload = r.json()
        rows = ((payload.get("data") or {}).get("rows") or [])
        out: dict[str, SymbolMeta] = {}
        for row in rows:
            symbol = str(row.get("symbol") or "").strip().upper()
            if not symbol:
                continue
            sector = str(row.get("sector") or "").strip() or None
            market_cap = _parse_market_cap(row.get("marketCap"))
            out[symbol] = SymbolMeta(symbol=symbol, sector=sector, market_cap=market_cap)
        return out
    except Exception:
        return {}


def _pick_sector_balanced_top(
    metas: list[SymbolMeta],
    target_count: int,
) -> tuple[list[SymbolMeta], dict[str, int]]:
    by_sector: dict[str, list[SymbolMeta]] = {}
    unknown: list[SymbolMeta] = []
    for m in metas:
        if m.market_cap is None or m.market_cap <= 0:
            unknown.append(m)
            continue
        if not m.sector:
            unknown.append(m)
            continue
        by_sector.setdefault(m.sector, []).append(m)

    for sector in by_sector:
        by_sector[sector].sort(key=lambda x: (-float(x.market_cap or 0.0), x.symbol))
    unknown.sort(key=lambda x: (-float(x.market_cap or 0.0), x.symbol))

    sectors = sorted(by_sector.keys())
    if not sectors:
        fallback = sorted(metas, key=lambda x: (-float(x.market_cap or 0.0), x.symbol))
        return fallback[:target_count], {}

    base = target_count // len(sectors)
    rem = target_count % len(sectors)
    alloc: dict[str, int] = {}
    for i, s in enumerate(sectors):
        alloc[s] = base + (1 if i < rem else 0)

    selected: list[SymbolMeta] = []
    per_sector_selected: dict[str, int] = {}
    leftovers: list[SymbolMeta] = []

    for s in sectors:
        rows = by_sector[s]
        take_n = min(alloc[s], len(rows))
        chosen = rows[:take_n]
        selected.extend(chosen)
        per_sector_selected[s] = take_n
        leftovers.extend(rows[take_n:])

    if len(selected) < target_count:
        leftovers.sort(key=lambda x: (-float(x.market_cap or 0.0), x.symbol))
        need = target_count - len(selected)
        selected.extend(leftovers[:need])

    if len(selected) < target_count:
        need = target_count - len(selected)
        selected.extend(unknown[:need])

    selected = sorted(selected, key=lambda x: (-float(x.market_cap or 0.0), x.symbol))[:target_count]
    selected_symbols = {s.symbol for s in selected}
    # Recompute final per-sector counts from final list.
    final_counts: dict[str, int] = {}
    for m in selected:
        final_counts[m.sector or "Unknown"] = final_counts.get(m.sector or "Unknown", 0) + 1
    # Keep deterministic symbol order in output file.
    selected = sorted((m for m in selected if m.symbol in selected_symbols), key=lambda x: x.symbol)
    return selected, final_counts


def main() -> None:
    parser = argparse.ArgumentParser(description="Build NASDAQ top-N static list balanced by sector.")
    parser.add_argument("--input", type=Path, default=Path("config/universe_symbols.txt"))
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("config/universe_symbols_nasdaq_sector_top200.txt"),
    )
    parser.add_argument("--target-count", type=int, default=200)
    parser.add_argument(
        "--summary-json",
        type=Path,
        default=Path("runtime/universe_symbols_nasdaq_sector_top200_summary.json"),
    )
    args = parser.parse_args()

    symbols = _read_symbols(args.input)
    if not symbols:
        raise SystemExit(f"No symbols found in {args.input}")

    screener = _fetch_nasdaq_screener()
    meta_rows = [screener.get(s, SymbolMeta(symbol=s, sector=None, market_cap=None)) for s in symbols]

    selected, counts = _pick_sector_balanced_top(meta_rows, target_count=max(1, int(args.target_count)))
    selected_symbols = sorted({m.symbol for m in selected})

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8") as f:
        f.write("# Static NASDAQ sector-balanced top list (market cap ranked within sector)\n")
        f.write(f"# GeneratedAtUTC: {datetime.now(timezone.utc).isoformat()}\n")
        f.write(f"# InputSymbols: {len(symbols)}\n")
        f.write(f"# ScreenerMatched: {sum(1 for m in meta_rows if m.market_cap is not None)}\n")
        f.write(f"# SelectedSymbols: {len(selected_symbols)}\n")
        f.write("# SectorCounts: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) + "\n")
        for s in selected_symbols:
            f.write(s + "\n")

    args.summary_json.parent.mkdir(parents=True, exist_ok=True)
    args.summary_json.write_text(
        json.dumps(
            {
                "generated_at_utc": datetime.now(timezone.utc).isoformat(),
                "input_symbols": len(symbols),
                "screener_matched": sum(1 for m in meta_rows if m.market_cap is not None),
                "selected_symbols": len(selected_symbols),
                "sector_counts": counts,
                "symbols": selected_symbols,
            },
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )

    print(f"Wrote: {args.output}")
    print(f"Summary: {args.summary_json}")
    print(f"Input symbols: {len(symbols)}")
    print(f"Selected symbols: {len(selected_symbols)}")
    print("Sector counts:")
    for k in sorted(counts):
        print(f"  - {k}: {counts[k]}")


if __name__ == "__main__":
    main()

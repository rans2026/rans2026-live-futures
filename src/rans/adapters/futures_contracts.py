from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FuturesContractSpec:
    symbol: str
    exchange: str
    currency: str
    multiplier: float
    tick_size: float


FUTURES_CONTRACT_SPECS: dict[str, FuturesContractSpec] = {
    "MES": FuturesContractSpec(symbol="MES", exchange="CME", currency="USD", multiplier=5.0, tick_size=0.25),
    "MNQ": FuturesContractSpec(symbol="MNQ", exchange="CME", currency="USD", multiplier=2.0, tick_size=0.25),
}


def normalize_futures_symbol(symbol: str) -> str:
    return (symbol or "").strip().upper()


def get_futures_contract_spec(symbol: str) -> FuturesContractSpec:
    normalized = normalize_futures_symbol(symbol)
    spec = FUTURES_CONTRACT_SPECS.get(normalized)
    if spec is None:
        supported = ", ".join(sorted(FUTURES_CONTRACT_SPECS))
        raise ValueError(f"Unsupported futures symbol: {symbol}. Supported: {supported}")
    return spec

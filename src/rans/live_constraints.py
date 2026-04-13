from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, time
from pathlib import Path


@dataclass
class StrategyTimeFilter:
    allowed_slots: list[tuple[time, time]] = field(default_factory=list)
    blocked_slots: list[tuple[time, time]] = field(default_factory=list)
    hard_start: time | None = None
    hard_stop: time | None = None


@dataclass
class LiveTradingConstraints:
    deleted_strategies: set[str] = field(default_factory=set)
    strategy_statuses: dict[str, str] = field(default_factory=dict)
    strategy_whitelists: dict[str, set[str]] = field(default_factory=dict)
    time_filters: dict[str, StrategyTimeFilter] = field(default_factory=dict)
    min_stop_loss_pct: float = 0.5
    min_entry_price: float = 20.0
    max_open_positions: int = 20


def _extract_yaml_block(markdown: str, anchor: str) -> str:
    anchor_idx = markdown.find(anchor)
    if anchor_idx < 0:
        return ""
    start = markdown.find("```yaml", anchor_idx)
    if start < 0:
        return ""
    start += len("```yaml")
    end = markdown.find("```", start)
    if end < 0:
        return ""
    return markdown[start:end]


def _parse_hhmm(value: str) -> time:
    return datetime.strptime(value.strip(), "%H:%M").time()


def _parse_slot(value: str) -> tuple[time, time]:
    left, right = [x.strip() for x in value.split("-", 1)]
    return (_parse_hhmm(left), _parse_hhmm(right))


def _in_slot(t: time, slot: tuple[time, time]) -> bool:
    start, end = slot
    return start <= t < end


def _normalize_strategy_name(name: str) -> str:
    return (name or "").strip().lower()


def _parse_strategy_whitelists(block: str) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    current: str | None = None
    in_whitelist = False
    for raw in block.splitlines():
        line = raw.rstrip()
        m_strategy = re.match(r"^\s{2}([A-Za-z0-9_]+):\s*$", line)
        if m_strategy:
            current = _normalize_strategy_name(m_strategy.group(1))
            out.setdefault(current, set())
            in_whitelist = False
            continue
        if current is None:
            continue
        if re.match(r"^\s{4}whitelist:\s*\[\s*\]\s*$", line):
            out[current] = set()
            in_whitelist = False
            continue
        if re.match(r"^\s{4}whitelist:\s*$", line):
            in_whitelist = True
            continue
        if in_whitelist:
            m_symbol = re.match(r"^\s{6}-\s*([A-Za-z0-9.\-_]+)", line)
            if m_symbol:
                out[current].add(m_symbol.group(1).upper())
                continue
            if re.match(r"^\s{2}[A-Za-z0-9_]+:\s*$", line):
                in_whitelist = False
    return out


def _parse_strategy_statuses(block: str) -> dict[str, str]:
    out: dict[str, str] = {}
    current: str | None = None
    for raw in block.splitlines():
        line = raw.rstrip()
        m_strategy = re.match(r"^\s{2}([A-Za-z0-9_]+):\s*$", line)
        if m_strategy:
            current = _normalize_strategy_name(m_strategy.group(1))
            continue
        if current is None:
            continue
        m_status = re.match(r"^\s{4}status:\s*([A-Za-z_]+)\s*$", line)
        if m_status:
            out[current] = m_status.group(1).strip().upper()
    return out


def _parse_time_filters(block: str) -> dict[str, StrategyTimeFilter]:
    out: dict[str, StrategyTimeFilter] = {}
    current: str | None = None
    mode: str | None = None
    for raw in block.splitlines():
        line = raw.rstrip()
        m_strategy = re.match(r"^\s{2}([A-Za-z0-9_]+):\s*$", line)
        if m_strategy:
            current = _normalize_strategy_name(m_strategy.group(1))
            out.setdefault(current, StrategyTimeFilter())
            mode = None
            continue
        if current is None:
            continue
        if re.match(r"^\s{4}allowed_slots:\s*$", line):
            mode = "allowed"
            continue
        if re.match(r"^\s{4}blocked_slots:\s*$", line):
            mode = "blocked"
            continue
        m_hard_start = re.match(r'^\s{4}hard_start:\s*"?([0-9]{2}:[0-9]{2})"?', line)
        if m_hard_start:
            out[current].hard_start = _parse_hhmm(m_hard_start.group(1))
            continue
        m_hard_stop = re.match(r'^\s{4}hard_stop:\s*"?([0-9]{2}:[0-9]{2})"?', line)
        if m_hard_stop:
            out[current].hard_stop = _parse_hhmm(m_hard_stop.group(1))
            continue
        m_slot = re.match(r'^\s{6}-\s*"([0-9]{2}:[0-9]{2}-[0-9]{2}:[0-9]{2})"', line)
        if m_slot and mode is not None:
            slot = _parse_slot(m_slot.group(1))
            if mode == "allowed":
                out[current].allowed_slots.append(slot)
            elif mode == "blocked":
                out[current].blocked_slots.append(slot)
    return out


def _parse_deleted_strategies(block: str) -> set[str]:
    out: set[str] = set()
    for raw in block.splitlines():
        m = re.match(r"^\s*-\s*([A-Za-z0-9_.\-]+)", raw.strip())
        if m:
            out.add(_normalize_strategy_name(m.group(1)))
    return out


def _parse_global_float(block: str, key: str, default: float) -> float:
    pattern = rf"^\s+{re.escape(key)}:\s*([0-9]+(?:\.[0-9]+)?)\s*$"
    for raw in block.splitlines():
        m = re.match(pattern, raw.rstrip())
        if m:
            return float(m.group(1))
    return default


def _parse_global_int(block: str, key: str, default: int) -> int:
    pattern = rf"^\s+{re.escape(key)}:\s*([0-9]+)\s*$"
    for raw in block.splitlines():
        m = re.match(pattern, raw.rstrip())
        if m:
            return int(m.group(1))
    return default


def load_live_trading_constraints(path: Path) -> LiveTradingConstraints:
    text = path.read_text(encoding="utf-8")
    global_block = _extract_yaml_block(text, "## 1. GLOBAL FILTERS")
    whitelist_block = _extract_yaml_block(text, "## 2. STRATEGY WHITELIST")
    time_block = _extract_yaml_block(text, "## 3. TIME-OF-DAY FILTERS")
    deleted_block = _extract_yaml_block(text, "## 3b. DELETED STRATEGIES")
    return LiveTradingConstraints(
        deleted_strategies=_parse_deleted_strategies(deleted_block),
        strategy_statuses=_parse_strategy_statuses(whitelist_block),
        strategy_whitelists=_parse_strategy_whitelists(whitelist_block),
        time_filters=_parse_time_filters(time_block),
        min_stop_loss_pct=_parse_global_float(global_block, "min_stop_loss_pct", 0.5),
        min_entry_price=_parse_global_float(global_block, "min_entry_price", 20.0),
        max_open_positions=_parse_global_int(
            global_block,
            "max_open_positions",
            _parse_global_int(global_block, "max_open", 20),
        ),
    )


def is_deleted_strategy(constraints: LiveTradingConstraints, strategy_name: str) -> bool:
    s = _normalize_strategy_name(strategy_name)
    if s in constraints.deleted_strategies:
        return True
    if s == "5m_wp_intraday_overnight_cross_section" and "5m_wp_intraday_overnight_cross" in constraints.deleted_strategies:
        return True
    return False


def is_symbol_whitelisted(constraints: LiveTradingConstraints, strategy_name: str, symbol: str) -> bool:
    s = _normalize_strategy_name(strategy_name)
    allowed = constraints.strategy_whitelists.get(s)
    if allowed is None:
        return True
    return symbol.upper() in allowed


def is_strategy_active(constraints: LiveTradingConstraints, strategy_name: str) -> bool:
    s = _normalize_strategy_name(strategy_name)
    status = constraints.strategy_statuses.get(s)
    if status is None:
        return True
    return status.upper() == "ACTIVE"


def is_time_allowed(constraints: LiveTradingConstraints, strategy_name: str, now_et: datetime) -> bool:
    s = _normalize_strategy_name(strategy_name)
    cfg = constraints.time_filters.get(s)
    if cfg is None:
        return True
    now_t = now_et.time()
    if cfg.hard_start is not None and now_t < cfg.hard_start:
        return False
    if cfg.hard_stop is not None and now_t >= cfg.hard_stop:
        return False
    if any(_in_slot(now_t, slot) for slot in cfg.blocked_slots):
        return False
    if cfg.allowed_slots:
        return any(_in_slot(now_t, slot) for slot in cfg.allowed_slots)
    return True

from __future__ import annotations

import json
import asyncio
import os
import sqlite3
import threading
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

import pytz
from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from rans.adapters.ibkr import IbkrBroker
from rans.adapters.telegram import NullNotifier, TelegramNotifier
from rans.config import settings
from rans.live_constraints import load_live_trading_constraints
from rans.live_control import load_live_control_state, save_live_control_state
from rans.persistence.live_db import LiveTradeDb


REPO_ROOT = Path(__file__).resolve().parents[3]
_BROKER_SNAPSHOT_CACHE: dict[str, Any] = {"payload": None, "ts": 0.0}
_BROKER_SNAPSHOT_TTL_SECONDS = 2.0
_BROKER_SNAPSHOT_LOCK = threading.Lock()


def _now_et() -> datetime:
    return datetime.now(pytz.timezone(settings.timezone))


def _format_dt(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S %Z")
    try:
        parsed = datetime.fromisoformat(str(value))
        return parsed.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(value)


def _read_json_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"exists": False}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            payload["exists"] = True
            return payload
    except Exception as exc:
        return {"exists": True, "error": str(exc)}
    return {"exists": True, "error": "State file did not contain a JSON object"}


def _safe_float(value: Any) -> float | None:
    try:
        return float(value)
    except Exception:
        return None


def _repo_path(path_like: Any) -> Path:
    path = Path(path_like)
    return path if path.is_absolute() else (REPO_ROOT / path).resolve()


def _dashboard_client_id() -> int:
    raw = os.getenv("IB_DASHBOARD_CLIENT_ID", "").strip()
    if raw:
        try:
            return int(raw)
        except Exception:
            pass
    return int(settings.ib_client_id) + 700


def _build_broker() -> IbkrBroker:
    return _build_broker_for_client(_dashboard_client_id())


def _build_broker_for_client(client_id: int) -> IbkrBroker:
    return IbkrBroker(
        host=settings.ib_host,
        port=settings.ib_port,
        client_id=client_id,
        tz_name=settings.timezone,
        client_id_fallback_attempts=settings.ib_client_id_fallback_attempts,
        bar_size_minutes=settings.trade_bar_size_minutes,
        recent_history_duration=settings.trade_recent_history_duration,
        cache_enabled=settings.market_data_cache_enabled,
        cache_dir=settings.market_data_cache_dir,
        cache_ttl_seconds=settings.market_data_cache_ttl_seconds,
        pacing_delay_seconds=settings.ib_pacing_delay_seconds,
        reconnect_max_wait_seconds=settings.ib_reconnect_max_wait_seconds,
    )


def _build_notifier():
    if settings.telegram_bot_token and settings.telegram_chat_id:
        return TelegramNotifier(
            settings.telegram_bot_token,
            settings.telegram_chat_id,
            fallback_file=settings.alert_fallback_file,
        )
    return NullNotifier()


def _remaining_open_orders_for_symbol(broker: IbkrBroker, symbol: str) -> list[dict[str, Any]]:
    try:
        broker.ib.reqAllOpenOrders()
    except Exception:
        pass
    try:
        broker.ib.sleep(0.75)
    except Exception:
        pass
    try:
        return [
            row
            for row in broker.list_open_orders()
            if str(row.get("symbol", "")).upper() == symbol.upper()
        ]
    except Exception:
        return []


def _ensure_thread_event_loop() -> None:
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())


def _live_db_payload(now: datetime) -> dict[str, Any]:
    db_path = _repo_path(settings.live_trade_db_path)
    db = LiveTradeDb(db_path)
    db.init()
    trade_summary = db.trade_summary(now)
    slippage = db.slippage_summary(now)
    rejected = db.rejected_summary(now)
    return {
        "trade_summary": asdict(trade_summary),
        "slippage": asdict(slippage),
        "rejected_summary": asdict(rejected),
        "rejected_orders": db.rejected_orders_for_day(now),
        "recent_closed_trades": db.recent_closed_trades(now, limit=20),
        "orders_today": db.session_order_count(now),
        "fills_today": db.session_fill_count(now),
        "realized_pnl_today": round(db.session_realized_pnl(now), 2),
        "db_path": str(db_path),
        "trade_actions": _trade_actions_for_day(db_path, now),
    }


def _ensure_trade_actions_table(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trade_actions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                strategy TEXT NOT NULL,
                side TEXT NOT NULL,
                qty INTEGER NOT NULL,
                order_ref TEXT NOT NULL,
                action_type TEXT NOT NULL,
                action_time TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                cancelled_orders INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_trade_actions_action_time
            ON trade_actions(action_time);
            """
        )


def _record_trade_action(
    *,
    db_path: Path,
    symbol: str,
    strategy: str,
    side: str,
    qty: int,
    order_ref: str,
    action_type: str,
    action_time: str,
    note: str,
    cancelled_orders: int,
) -> None:
    _ensure_trade_actions_table(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO trade_actions (
                symbol, strategy, side, qty, order_ref,
                action_type, action_time, note, cancelled_orders
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                symbol,
                strategy,
                side,
                int(qty),
                order_ref,
                action_type,
                action_time,
                note,
                int(cancelled_orders),
            ),
        )


def _trade_actions_for_day(db_path: Path, now: datetime) -> list[dict[str, Any]]:
    if not db_path.exists():
        return []
    _ensure_trade_actions_table(db_path)
    day_prefix = now.date().isoformat()
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT symbol, strategy, side, qty, order_ref, action_type, action_time, note, cancelled_orders
            FROM trade_actions
            WHERE substr(action_time, 1, 10) = ?
            ORDER BY id DESC
            """,
            (day_prefix,),
        ).fetchall()
    return [dict(row) for row in rows]


def _latest_live_order_by_symbol() -> dict[str, dict[str, Any]]:
    db_path = _repo_path(settings.live_trade_db_path)
    if not db_path.exists():
        return {}
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT symbol, strategy, side, qty, signal_time, placed_time,
                   planned_entry, stop_loss, target, order_ref, status, status_updated_time, closed_time, close_reason
            FROM live_orders
            ORDER BY id DESC
            """
        ).fetchall()
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        symbol = str(row["symbol"])
        if symbol not in latest:
            latest[symbol] = dict(row)
    return latest


def _latest_live_order_by_ref() -> dict[str, dict[str, Any]]:
    db_path = _repo_path(settings.live_trade_db_path)
    if not db_path.exists():
        return {}
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT order_ref, symbol, strategy, side, qty, status, close_reason
            FROM live_orders
            ORDER BY id DESC
            """
        ).fetchall()
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        order_ref = str(row["order_ref"] or "")
        if order_ref and order_ref not in latest:
            latest[order_ref] = dict(row)
    return latest


def _remove_symbol_from_state(symbol: str) -> None:
    state_path = _repo_path(settings.live_state_file)
    if not state_path.exists():
        return
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        return
    managed_keys = set(data.get("managed_keys", []))
    pending = dict(data.get("pending", {}))
    managed_keys = {
        key for key in managed_keys if ((key.split(":", 1)[1] if ":" in key else key) != symbol)
    }
    pending = {
        key: value
        for key, value in pending.items()
        if str((value or {}).get("symbol", key.split(":", 1)[-1])) != symbol
    }
    payload = {"managed_keys": sorted(managed_keys), "pending": pending}
    text = json.dumps(payload, indent=2)
    tmp = state_path.with_suffix(".json.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, state_path)
    state_path.with_suffix(".json.bak").write_text(text, encoding="utf-8")


def _enrich_positions_from_live_db(positions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    latest_orders = _latest_live_order_by_symbol()
    enriched: list[dict[str, Any]] = []
    for row in positions:
        symbol = str(row.get("symbol") or "")
        latest = latest_orders.get(symbol)
        item = dict(row)
        if latest is not None:
            item["entry_price"] = latest.get("planned_entry", item.get("entry_price"))
            item["stop_loss"] = latest.get("stop_loss", item.get("stop_loss"))
            item["target"] = latest.get("target", item.get("target"))
            item["strategy_tags"] = latest.get("strategy", item.get("strategy_tags"))
            item["trade_type"] = latest.get("side", item.get("trade_type"))
            if latest.get("signal_time"):
                item["opened_at"] = _format_dt(latest.get("signal_time"))
        enriched.append(item)
    return enriched


def _constraints_payload() -> dict[str, Any]:
    path = _repo_path(settings.live_constraints_file)
    if not path.exists():
        return {"exists": False, "path": str(path), "error": "Constraints file not found"}
    try:
        constraints = load_live_trading_constraints(path)
        active = [
            name
            for name, status in constraints.strategy_statuses.items()
            if str(status).upper() == "ACTIVE"
        ]
        suspended = [
            name
            for name, status in constraints.strategy_statuses.items()
            if str(status).upper() == "SUSPENDED"
        ]
        strategy_rows = []
        names = sorted(set(constraints.strategy_whitelists) | set(constraints.time_filters))
        for name in names:
            time_filter = constraints.time_filters.get(name)
            strategy_rows.append(
                {
                    "name": name,
                    "status": constraints.strategy_statuses.get(name, "UNKNOWN"),
                    "whitelist_count": len(constraints.strategy_whitelists.get(name, set())),
                    "allowed_slots": len(time_filter.allowed_slots) if time_filter else 0,
                }
            )
        return {
            "exists": True,
            "path": str(path),
            "active_count": len(active),
            "suspended_count": len(suspended),
            "deleted_count": len(constraints.deleted_strategies),
            "whitelist_count": len(constraints.strategy_whitelists),
            "time_filter_count": len(constraints.time_filters),
            "min_entry_price": constraints.min_entry_price,
            "min_stop_loss_pct": constraints.min_stop_loss_pct,
            "max_open_positions": constraints.max_open_positions,
            "strategies": strategy_rows,
        }
    except Exception as exc:
        return {"exists": True, "path": str(path), "error": str(exc)}


def _constraints_doc_payload() -> dict[str, Any]:
    path = _repo_path(settings.live_constraints_file)
    if not path.exists():
        return {"exists": False, "path": str(path), "content": "", "error": "Constraints file not found"}
    try:
        return {
            "exists": True,
            "path": str(path),
            "content": path.read_text(encoding="utf-8"),
            "error": None,
        }
    except Exception as exc:
        return {"exists": True, "path": str(path), "content": "", "error": str(exc)}


def _ibkr_payload(include_broker: bool) -> dict[str, Any]:
    if not include_broker:
        return {
            "connected": False,
            "skipped": True,
            "error": "Broker snapshot skipped",
            "account_equity": None,
            "buying_power": None,
            "positions": [],
            "open_orders": [],
            "recent_fills": [],
        }
    now_monotonic = time.monotonic()
    cached = _BROKER_SNAPSHOT_CACHE.get("payload")
    cached_ts = float(_BROKER_SNAPSHOT_CACHE.get("ts") or 0.0)
    if cached is not None and (now_monotonic - cached_ts) <= _BROKER_SNAPSHOT_TTL_SECONDS:
        return dict(cached)
    with _BROKER_SNAPSHOT_LOCK:
        cached = _BROKER_SNAPSHOT_CACHE.get("payload")
        cached_ts = float(_BROKER_SNAPSHOT_CACHE.get("ts") or 0.0)
        if cached is not None and (time.monotonic() - cached_ts) <= _BROKER_SNAPSHOT_TTL_SECONDS:
            return dict(cached)
        _ensure_thread_event_loop()
        broker = _build_broker()
        payload: dict[str, Any] = {
            "connected": False,
            "skipped": False,
            "error": None,
            "client_id": _dashboard_client_id(),
            "account_equity": None,
            "buying_power": None,
            "positions": [],
            "open_orders": [],
            "recent_fills": [],
        }
        try:
            payload["account_equity"] = _safe_float(broker.account_equity())
            try:
                payload["buying_power"] = _safe_float(broker.buying_power())
            except Exception as exc:
                payload["buying_power_error"] = str(exc)
            try:
                # The dashboard can tolerate delayed quotes; this avoids repeated
                # real-time subscription errors for futures top-of-book snapshots.
                broker.ib.reqMarketDataType(3)
            except Exception as exc:
                payload["market_data_mode_error"] = str(exc)
            try:
                broker.ib.reqAllOpenOrders()
            except Exception as exc:
                payload["open_orders_error"] = str(exc)
            payload["positions"] = _enrich_positions_from_live_db([
                {**row, "opened_at": _format_dt(row.get("opened_at"))}
                for row in broker.list_positions_detailed()
            ])
            open_orders = broker.list_open_orders()
            order_state_by_ref = _latest_live_order_by_ref()
            open_position_symbols = {str(row.get("symbol", "")) for row in payload["positions"]}
            payload["open_orders"] = [
                row
                for row in open_orders
                if not (
                    str(row.get("symbol", "")) not in open_position_symbols
                    and str(order_state_by_ref.get(str(row.get("order_ref", "")) or "", {}).get("status", "")).lower()
                    in {"closed", "user_closed", "cancelled"}
                )
            ]
            payload["recent_fills"] = broker.list_recent_fills(limit=80)
            payload["connected"] = True
        except Exception as exc:
            payload["error"] = str(exc)
        finally:
            try:
                broker.ib.disconnect()
            except Exception:
                pass
        _BROKER_SNAPSHOT_CACHE["payload"] = dict(payload)
        _BROKER_SNAPSHOT_CACHE["ts"] = time.monotonic()
        return payload


def load_live_dashboard_snapshot(*, include_broker: bool = True) -> dict[str, Any]:
    now = _now_et()
    db_payload = _live_db_payload(now)
    ibkr = _ibkr_payload(include_broker)
    positions = ibkr.get("positions", [])
    unrealized = round(
        sum(float(row.get("unrealized_pnl") or 0.0) for row in positions),
        2,
    )
    control = load_live_control_state(_repo_path(settings.live_active_node_state_file), settings.live_node_name)
    return {
        "as_of": now.isoformat(),
        "as_of_label": now.strftime("%A, %b %d %Y %I:%M:%S %p %Z"),
        "node_name": settings.live_node_name,
        "control": asdict(control),
        "state_file": str(_repo_path(settings.live_state_file)),
        "state": _read_json_file(_repo_path(settings.live_state_file)),
        "constraints": _constraints_payload(),
        "ibkr": ibkr,
        "db": db_payload,
        "paths": {
            "constraints": str(_repo_path(settings.live_constraints_file)),
            "db": str(_repo_path(settings.live_trade_db_path)),
            "state": str(_repo_path(settings.live_state_file)),
        },
        "summary": {
            "account_equity": ibkr.get("account_equity"),
            "buying_power": ibkr.get("buying_power"),
            "open_positions": len(positions),
            "open_orders": len(ibkr.get("open_orders", [])),
            "recent_fills": len(ibkr.get("recent_fills", [])),
            "unrealized_pnl": unrealized,
            "realized_pnl_today": db_payload["realized_pnl_today"],
            "total_pnl_today": round(unrealized + db_payload["realized_pnl_today"], 2),
            "orders_today": db_payload["orders_today"],
            "fills_today": db_payload["fills_today"],
            "rejected_today": db_payload["rejected_summary"]["count"],
        },
    }


def _dashboard_html() -> str:
    return """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>RANS2026 Live Futures Command Deck</title>
  <link rel="stylesheet" href="/static/style.css">
</head>
<body>
  <main class="shell">
    <section class="hero">
      <div class="hero-copy">
        <p class="eyebrow">RANS2026 Live Futures</p>
        <h1>Command Deck</h1>
        <p class="lede">A live trading console for futures execution, risk visibility, rejected setups, and broker state in one place.</p>
        <div class="hero-strip">
          <div class="hero-stat">
            <span>Universe</span>
            <strong id="hero-universe">--</strong>
          </div>
          <div class="hero-stat">
            <span>Active Strategies</span>
            <strong id="hero-strategies">--</strong>
          </div>
          <div class="hero-stat">
            <span>Node</span>
            <strong id="hero-node">--</strong>
          </div>
        </div>
      </div>
      <div class="hero-card">
        <span id="connection-pill" class="pill ghost">Loading</span>
        <strong id="clock">--</strong>
        <small id="node">node: --</small>
        <div id="health-notes" class="health-notes"></div>
      </div>
    </section>

    <section class="status-deck">
      <article class="metric hero-metric capital"><span>Capital</span><strong id="capital">$0.00</strong><small>IBKR net liquidation</small></article>
      <article class="metric hero-metric capital"><span>Buying Power</span><strong id="buying-power">$0.00</strong><small>available deployable capital</small></article>
      <article class="metric hero-metric pnl-total"><span>Total P&L Today</span><strong id="total-pnl">$0.00</strong><small>realized + open unrealized</small></article>
      <div class="mini-grid">
        <article class="mini-metric"><span>Unrealized</span><strong id="unrealized-pnl">$0.00</strong><small id="open-position-count">0 positions</small></article>
        <article class="mini-metric"><span>Realized</span><strong id="realized-pnl">$0.00</strong><small id="trade-count">0 closed trades</small></article>
        <article class="mini-metric"><span>Orders</span><strong id="order-count">0</strong><small id="fill-count">0 fills today</small></article>
        <article class="mini-metric risk"><span>Rejected</span><strong id="rejected-count">0</strong><small id="missed-gain">$0 missed potential</small></article>
      </div>
    </section>

    <section class="panel-grid">
      <article class="panel wide">
        <div class="panel-head"><div><p class="eyebrow">Exposure</p><h2>Open Positions</h2></div><span id="equity-chip" class="chip">equity --</span></div>
        <div id="positions" class="table-wrap"></div>
      </article>
      <article class="panel">
        <div class="panel-head"><div><p class="eyebrow">Protection</p><h2>Open Orders</h2></div><span id="orders-chip" class="chip">--</span></div>
        <div id="orders" class="table-wrap compact"></div>
      </article>
    </section>

    <section class="panel-grid">
      <article class="panel">
        <div class="panel-head"><div><p class="eyebrow">Session Tape</p><h2>Recent Fills</h2></div><span id="fills-chip" class="chip">--</span></div>
        <div id="fills" class="table-wrap compact"></div>
      </article>
      <article class="panel">
        <div class="panel-head"><div><p class="eyebrow">Outcome</p><h2>Recent P&L</h2></div><span id="closed-chip" class="chip">-- closed</span></div>
        <div id="closed-trades" class="table-wrap compact"></div>
      </article>
    </section>

    <section class="panel-grid">
      <article class="panel">
        <div class="panel-head"><div><p class="eyebrow">Gates</p><h2>Live Constraints</h2></div><div class="panel-actions"><button id="view-constraints-doc" type="button" class="ghost-button">Open Spec</button><span id="constraints-chip" class="chip">-- active</span></div></div>
        <div id="constraints" class="constraint-list"></div>
        <div class="meta-strip">
          <span>Constraints Path</span>
          <code id="constraints-path">--</code>
        </div>
      </article>
    </section>

    <section class="panel-grid">
      <article class="panel">
        <div class="panel-head"><div><p class="eyebrow">Control</p><h2>Active Node</h2></div><span id="control-chip" class="chip">--</span></div>
        <form class="control-form" action="/admin/take-over-here" method="post">
          <input name="note" placeholder="Optional note for handoff log">
          <button type="submit">Mark This Node Active</button>
        </form>
        <pre id="state"></pre>
      </article>
      <article class="panel">
        <div class="panel-head"><div><p class="eyebrow">Friction</p><h2>Rejected Orders</h2></div><span id="slippage-chip" class="chip">slippage --</span></div>
        <div id="rejections" class="table-wrap compact"></div>
        <div class="meta-strip">
          <span>Live DB</span>
          <code id="db-path">--</code>
        </div>
      </article>
    </section>
  </main>
  <aside id="constraints-drawer" class="drawer hidden" aria-hidden="true">
    <div class="drawer-backdrop"></div>
    <div class="drawer-panel">
      <div class="drawer-head">
        <div>
          <p class="eyebrow">Documentation</p>
          <h2 id="drawer-title">Live Constraints Spec</h2>
        </div>
        <button id="close-drawer" type="button" class="ghost-button">Close</button>
      </div>
      <div class="meta-strip">
        <span>Source</span>
        <code id="drawer-path">--</code>
      </div>
      <pre id="constraints-doc" class="doc-viewer">Loading…</pre>
    </div>
  </aside>
  <script>
    const money = (n) => n === null || n === undefined ? '--' : new Intl.NumberFormat('en-US', {style:'currency', currency:'USD'}).format(n);
    const signed = (n) => {
      const text = money(n || 0);
      return (Number(n || 0) > 0 ? '+' : '') + text;
    };
    const clsFor = (n) => Number(n || 0) >= 0 ? 'positive' : 'negative';
    const esc = (v) => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    const table = (headers, rows, empty) => {
      if (!rows || rows.length === 0) return `<div class="empty">${empty}</div>`;
      return `<table><thead><tr>${headers.map(h => `<th>${esc(h)}</th>`).join('')}</tr></thead><tbody>${rows.join('')}</tbody></table>`;
    };
    function setMoney(id, value) {
      const el = document.getElementById(id);
      el.textContent = signed(value);
      el.classList.remove('positive', 'negative');
      el.classList.add(clsFor(value));
    }
    let constraintsDocCache = null;
    async function loadConstraintsDoc() {
      if (constraintsDocCache) return constraintsDocCache;
      const res = await fetch('/api/constraints-doc', {cache: 'no-store'});
      constraintsDocCache = await res.json();
      return constraintsDocCache;
    }
    async function openConstraintsDrawer(title) {
      const payload = await loadConstraintsDoc();
      document.getElementById('drawer-title').textContent = title || 'Live Constraints Spec';
      document.getElementById('drawer-path').textContent = payload.path || '--';
      document.getElementById('constraints-doc').textContent = payload.error ? `Error: ${payload.error}` : (payload.content || 'No documentation available.');
      const drawer = document.getElementById('constraints-drawer');
      drawer.classList.remove('hidden');
      drawer.setAttribute('aria-hidden', 'false');
    }
    function closeConstraintsDrawer() {
      const drawer = document.getElementById('constraints-drawer');
      drawer.classList.add('hidden');
      drawer.setAttribute('aria-hidden', 'true');
    }
    async function refresh() {
      const res = await fetch('/api/live?include_broker=true', {cache: 'no-store'});
      const data = await res.json();
      document.getElementById('clock').textContent = data.as_of_label || '--';
      document.getElementById('node').textContent = `node: ${data.node_name || '--'}`;
      const pill = document.getElementById('connection-pill');
      pill.textContent = data.ibkr.connected ? 'IBKR Online' : (data.ibkr.skipped ? 'Broker Skipped' : 'IBKR Offline');
      pill.className = `pill ${data.ibkr.connected ? 'ok' : 'bad'}`;
      document.getElementById('hero-universe').textContent = data.constraints.whitelist_count || 0;
      document.getElementById('hero-strategies').textContent = data.constraints.active_count || 0;
      document.getElementById('hero-node').textContent = data.node_name || '--';
      document.getElementById('capital').textContent = money(data.summary.account_equity);
      document.getElementById('buying-power').textContent = money(data.summary.buying_power);
      setMoney('total-pnl', data.summary.total_pnl_today);
      setMoney('unrealized-pnl', data.summary.unrealized_pnl);
      setMoney('realized-pnl', data.summary.realized_pnl_today);
      document.getElementById('order-count').textContent = data.summary.open_orders;
      document.getElementById('rejected-count').textContent = data.summary.rejected_today;
      document.getElementById('open-position-count').textContent = `${data.summary.open_positions} positions`;
      document.getElementById('trade-count').textContent = `${data.db.trade_summary.trades} closed trades`;
      document.getElementById('fill-count').textContent = `${data.summary.fills_today} fills today`;
      document.getElementById('missed-gain').textContent = `${money(data.db.rejected_summary.total_potential_gain)} missed potential`;
      document.getElementById('equity-chip').textContent = `equity ${money(data.ibkr.account_equity)}`;
      document.getElementById('orders-chip').textContent = `${data.summary.open_orders} open`;
      document.getElementById('fills-chip').textContent = `${data.ibkr.recent_fills.length} recent`;
      document.getElementById('closed-chip').textContent = `${(data.db.recent_closed_trades || []).length} closed`;
      document.getElementById('constraints-chip').textContent = `${data.constraints.active_count || 0} active`;
      document.getElementById('control-chip').textContent = data.control.active_node || '--';
      document.getElementById('constraints-path').textContent = data.paths.constraints || '--';
      document.getElementById('db-path').textContent = data.paths.db || '--';
      const avgSlip = data.db.slippage.avg_slippage_cents;
      document.getElementById('slippage-chip').textContent = avgSlip === null ? 'slippage --' : `${avgSlip}c avg`;
      const notes = [];
      if (data.ibkr.error) notes.push(`Broker: ${data.ibkr.error}`);
      if (data.constraints.error) notes.push(`Constraints: ${data.constraints.error}`);
      if (data.state.error) notes.push(`State: ${data.state.error}`);
      document.getElementById('health-notes').innerHTML = notes.length ? notes.map(n => `<div class="health-note">${esc(n)}</div>`).join('') : '<div class="health-note ok-note">All live dashboard data sources healthy.</div>';
      document.getElementById('positions').innerHTML = table(
        ['Symbol','Qty','Trade Type','Entry Time','Entry','Current','SL','Target','Unrealized','Tags','Action'],
        data.ibkr.positions.map(p => `<tr><td class="symbol">${esc(p.symbol)}</td><td>${esc(p.quantity)}</td><td>${esc(p.trade_type || '--')}</td><td>${esc(p.opened_at)}</td><td>${money(p.entry_price)}</td><td>${money(p.current_price)}</td><td>${money(p.stop_loss)}</td><td>${money(p.target)}</td><td class="${clsFor(p.unrealized_pnl)}">${signed(p.unrealized_pnl)}</td><td>${esc(p.strategy_tags)}</td><td><button type="button" class="danger-button close-trade-button" data-symbol="${esc(p.symbol)}">Close Trade</button></td></tr>`),
        'No open positions from IBKR.'
      );
      const openPositionSymbols = new Set((data.ibkr.positions || []).map(p => String(p.symbol || '')));
      document.getElementById('orders').innerHTML = table(
        ['Symbol','Action','Type','Qty','Limit','Stop','Status','Action'],
        data.ibkr.open_orders.map(o => {
          const orphan = !openPositionSymbols.has(String(o.symbol || ''));
          let actionCell = `<span class="muted-inline">Managed</span>`;
          if (String(o.order_type || '') === 'LMT') {
            actionCell = `<button type="button" class="ghost-button update-target-button" data-symbol="${esc(o.symbol)}" data-target="${esc(o.limit_price)}">Update TGT</button>`;
          } else if (orphan) {
            actionCell = `<button type="button" class="danger-button cancel-orphan-button" data-symbol="${esc(o.symbol)}">Cancel Orphan</button>`;
          } else {
            actionCell = `<span class="muted-inline">SL app-managed</span>`;
          }
          return `<tr><td class="symbol">${esc(o.symbol)}</td><td>${esc(o.action)}</td><td>${esc(o.order_type)}</td><td>${esc(o.quantity)}</td><td>${money(o.limit_price)}</td><td>${money(o.stop_price)}</td><td>${esc(o.status)}</td><td>${actionCell}</td></tr>`;
        }),
        'No open orders.'
      );
      document.getElementById('fills').innerHTML = table(
        ['Time','Symbol','Side','Shares','Price','Ref'],
        data.ibkr.recent_fills.slice().reverse().map(f => `<tr><td>${esc(f.time)}</td><td class="symbol">${esc(f.symbol)}</td><td>${esc(f.side)}</td><td>${esc(f.shares)}</td><td>${money(f.price)}</td><td>${esc(f.order_ref)}</td></tr>`),
        'No recent fills returned by IBKR.'
      );
      document.getElementById('closed-trades').innerHTML = table(
        ['Date','Symbol','Entry','Exit','P&L','Reason','Duration'],
        data.db.recent_closed_trades.map(t => `<tr><td>${esc(t.date)}</td><td class="symbol">${esc(t.symbol)}</td><td>${money(t.entry)}</td><td>${money(t.exit)}</td><td class="${clsFor(t.pnl)}">${signed(t.pnl)}</td><td>${esc(t.reason)}</td><td>${esc(t.duration)}</td></tr>`),
        'No closed trades today.'
      );
      document.getElementById('rejections').innerHTML = table(
        ['Time','Symbol','Strategy','Side','Qty','Entry','Stop','Target','Reason','Potential'],
        data.db.rejected_orders.map(r => `<tr><td>${esc(r.rejected_time)}</td><td class="symbol">${esc(r.symbol)}</td><td>${esc(r.strategy)}</td><td>${esc(r.side)}</td><td>${esc(r.qty)}</td><td>${money(r.planned_entry)}</td><td>${money(r.stop_loss)}</td><td>${money(r.target)}</td><td>${esc(r.reject_reason)}</td><td>${money(r.potential_gain)}</td></tr>`),
        'No rejected orders today.'
      );
      const constraintRows = (data.constraints.strategies || []).map(s => `<button type="button" class="constraint-row" data-constraint-name="${esc(s.name)}"><strong>${esc(s.name)}</strong><span class="constraint-status ${String(s.status).toLowerCase()}">${esc(s.status)}</span><small>${s.whitelist_count} symbols · ${s.allowed_slots} slots</small></button>`).join('');
      document.getElementById('constraints').innerHTML = data.constraints.error ? `<div class="empty bad-text">${esc(data.constraints.error)}</div>` : constraintRows;
      document.querySelectorAll('.constraint-row[data-constraint-name]').forEach(el => {
        el.addEventListener('click', () => openConstraintsDrawer(`Constraint Spec: ${el.getAttribute('data-constraint-name')}`));
      });
      document.querySelectorAll('.close-trade-button[data-symbol]').forEach(el => {
        el.addEventListener('click', async () => {
          const symbol = el.getAttribute('data-symbol');
          if (!symbol) return;
          const ok = window.confirm(`Close live trade for ${symbol}? This will cancel open orders and send a market exit.`);
          if (!ok) return;
          el.disabled = true;
          try {
            const res = await fetch('/admin/close-trade', {
              method: 'POST',
              headers: {'Content-Type': 'application/x-www-form-urlencoded'},
              body: new URLSearchParams({symbol, note: 'dashboard_manual_close'}).toString(),
            });
            const payload = await res.json();
            if (!res.ok || !payload.ok) {
              throw new Error(payload.error || `HTTP ${res.status}`);
            }
            await refresh();
          } catch (err) {
            window.alert(`Close trade failed for ${symbol}: ${err}`);
          } finally {
            el.disabled = false;
          }
        });
      });
      document.querySelectorAll('.cancel-orphan-button[data-symbol]').forEach(el => {
        el.addEventListener('click', async () => {
          const symbol = el.getAttribute('data-symbol');
          if (!symbol) return;
          const ok = window.confirm(`Cancel orphan open orders for ${symbol}? This will only cancel the broker orders for that symbol and will not open or close a position.`);
          if (!ok) return;
          el.disabled = true;
          try {
            const res = await fetch('/admin/cancel-orphan-orders', {
              method: 'POST',
              headers: {'Content-Type': 'application/x-www-form-urlencoded'},
              body: new URLSearchParams({symbol, note: 'dashboard_cancel_orphan_orders'}).toString(),
            });
            const payload = await res.json();
            if (!res.ok || !payload.ok) {
              throw new Error(payload.error || `HTTP ${res.status}`);
            }
            await refresh();
          } catch (err) {
            window.alert(`Cancel orphan orders failed for ${symbol}: ${err}`);
          } finally {
            el.disabled = false;
          }
        });
      });
      document.querySelectorAll('.update-target-button[data-symbol]').forEach(el => {
        el.addEventListener('click', async () => {
          const symbol = el.getAttribute('data-symbol');
          const currentTarget = el.getAttribute('data-target') || '';
          if (!symbol) return;
          const proposed = window.prompt(`Update target for ${symbol}`, currentTarget);
          if (proposed === null) return;
          const newTarget = Number(proposed);
          if (!Number.isFinite(newTarget) || newTarget <= 0) {
            window.alert(`Invalid target for ${symbol}: ${proposed}`);
            return;
          }
          el.disabled = true;
          try {
            const res = await fetch('/admin/update-target', {
              method: 'POST',
              headers: {'Content-Type': 'application/x-www-form-urlencoded'},
              body: new URLSearchParams({symbol, target: String(newTarget), note: 'dashboard_update_target'}).toString(),
            });
            const payload = await res.json();
            if (!res.ok || !payload.ok) {
              throw new Error(payload.error || `HTTP ${res.status}`);
            }
            await refresh();
          } catch (err) {
            window.alert(`Update target failed for ${symbol}: ${err}`);
          } finally {
            el.disabled = false;
          }
        });
      });
      document.getElementById('state').textContent = JSON.stringify({active_node: data.control, state_file: data.state_file, state: data.state}, null, 2);
    }
    document.getElementById('view-constraints-doc').addEventListener('click', () => openConstraintsDrawer('Live Constraints Spec'));
    document.getElementById('close-drawer').addEventListener('click', closeConstraintsDrawer);
    document.querySelector('#constraints-drawer .drawer-backdrop').addEventListener('click', closeConstraintsDrawer);
    refresh();
    setInterval(refresh, 5000);
  </script>
</body>
</html>"""


def create_live_dashboard_app() -> FastAPI:
    app = FastAPI(
        title="RANS2026 Live Futures Dashboard",
        description="Live-only dashboard and API for RANS2026 futures trading.",
        version="1.0.0",
    )
    base = Path(__file__).resolve().parent
    app.mount("/static", StaticFiles(directory=str(base / "static")), name="static")

    @app.get("/", response_class=HTMLResponse)
    def dashboard() -> HTMLResponse:
        return HTMLResponse(_dashboard_html())

    @app.get("/api/v1/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": "rans2026-live-futures-dashboard"}

    @app.get("/favicon.ico")
    def favicon() -> Response:
        return Response(status_code=204)

    @app.get("/api/live")
    def api_live(include_broker: bool = Query(default=True)) -> JSONResponse:
        return JSONResponse(load_live_dashboard_snapshot(include_broker=include_broker))

    @app.get("/api/constraints-doc")
    def api_constraints_doc() -> JSONResponse:
        return JSONResponse(_constraints_doc_payload())

    @app.post("/admin/take-over-here")
    async def take_over_here(request: Request, note: str = Form(default="")) -> RedirectResponse:
        save_live_control_state(
            _repo_path(settings.live_active_node_state_file),
            active_node=settings.live_node_name,
            requested_by=str(request.client.host if request.client else "dashboard"),
            note=note,
        )
        return RedirectResponse("/", status_code=303)

    @app.post("/admin/close-trade")
    def close_trade(symbol: str = Form(...), note: str = Form(default="")) -> JSONResponse:
        symbol = str(symbol or "").strip().upper()
        if not symbol:
            return JSONResponse({"ok": False, "error": "symbol is required"}, status_code=400)

        latest = _latest_live_order_by_symbol().get(symbol)
        db_path = _repo_path(settings.live_trade_db_path)
        live_db = LiveTradeDb(db_path)
        live_db.init()
        # Use IB client 0 for operator-driven close actions so we can bind and
        # cancel bracket orders originally placed by the live trader client.
        broker = _build_broker_for_client(0)
        try:
            cancelled_orders = broker.cancel_all_orders_for_symbol(symbol, auto_bind=True)
            close_order_ref = str((latest or {}).get("order_ref", "") or "").strip() or None
            broker.close_position_market(symbol, order_ref=close_order_ref)
            remaining_orders = _remaining_open_orders_for_symbol(broker, symbol)
        except Exception as exc:
            try:
                broker.ib.disconnect()
            except Exception:
                pass
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
        finally:
            try:
                broker.ib.disconnect()
            except Exception:
                pass

        if remaining_orders:
            return JSONResponse(
                {
                    "ok": False,
                    "error": f"{len(remaining_orders)} open broker order(s) still remain for {symbol} after close attempt",
                    "remaining_orders": remaining_orders,
                },
                status_code=409,
            )

        now = _now_et().isoformat()
        if latest is not None:
            live_db.mark_user_closed(
                order_ref=str(latest.get("order_ref", "") or ""),
                status_time=now,
                reason="dashboard_manual_close",
            )
            _record_trade_action(
                db_path=db_path,
                symbol=symbol,
                strategy=str(latest.get("strategy", "unknown") or "unknown"),
                side=str(latest.get("side", "") or ""),
                qty=int(latest.get("qty", 0) or 0),
                order_ref=str(latest.get("order_ref", "") or ""),
                action_type="user_closed",
                action_time=now,
                note=str(note or ""),
                cancelled_orders=cancelled_orders,
            )
            _build_notifier().alert(
                "\n".join(
                    [
                        f"Manual Close: {symbol}",
                        f"Strategy: {latest.get('strategy', 'unknown')}",
                        f"Side: {latest.get('side', '')}",
                        f"Qty: {latest.get('qty', '')}",
                        f"Action: user_closed",
                        f"Cancelled Orders: {cancelled_orders}",
                        f"Order Ref: {latest.get('order_ref', '')}",
                    ]
                )
            )
        _remove_symbol_from_state(symbol)
        return JSONResponse(
            {
                "ok": True,
                "symbol": symbol,
                "cancelled_orders": cancelled_orders,
                "action_type": "user_closed",
            }
        )

    @app.post("/admin/cancel-orphan-orders")
    def cancel_orphan_orders(symbol: str = Form(...), note: str = Form(default="")) -> JSONResponse:
        symbol = str(symbol or "").strip().upper()
        if not symbol:
            return JSONResponse({"ok": False, "error": "symbol is required"}, status_code=400)

        db_path = _repo_path(settings.live_trade_db_path)
        latest = _latest_live_order_by_symbol().get(symbol)
        broker = _build_broker_for_client(0)
        try:
            cancelled_orders = broker.cancel_all_orders_for_symbol(symbol, auto_bind=True)
            remaining_orders = _remaining_open_orders_for_symbol(broker, symbol)
        except Exception as exc:
            try:
                broker.ib.disconnect()
            except Exception:
                pass
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
        finally:
            try:
                broker.ib.disconnect()
            except Exception:
                pass

        if remaining_orders:
            return JSONResponse(
                {
                    "ok": False,
                    "error": f"{len(remaining_orders)} open broker order(s) still remain for {symbol} after cancel attempt",
                    "remaining_orders": remaining_orders,
                },
                status_code=409,
            )

        action_time = _now_et().isoformat()
        _record_trade_action(
            db_path=db_path,
            symbol=symbol,
            strategy=str((latest or {}).get("strategy", "unknown") or "unknown"),
            side=str((latest or {}).get("side", "") or ""),
            qty=int((latest or {}).get("qty", 0) or 0),
            order_ref=str((latest or {}).get("order_ref", "") or ""),
            action_type="cancel_orphan_orders",
            action_time=action_time,
            note=str(note or ""),
            cancelled_orders=cancelled_orders,
        )
        _build_notifier().alert(
            "\n".join(
                [
                    f"Cancel Orphan Orders: {symbol}",
                    f"Action: cancel_orphan_orders",
                    f"Cancelled Orders: {cancelled_orders}",
                    f"Order Ref: {str((latest or {}).get('order_ref', '') or '')}",
                ]
            )
        )
        return JSONResponse(
            {
                "ok": True,
                "symbol": symbol,
                "cancelled_orders": cancelled_orders,
                "action_type": "cancel_orphan_orders",
            }
        )

    @app.post("/admin/update-target")
    def update_target(symbol: str = Form(...), target: float = Form(...), note: str = Form(default="")) -> JSONResponse:
        symbol = str(symbol or "").strip().upper()
        if not symbol:
            return JSONResponse({"ok": False, "error": "symbol is required"}, status_code=400)
        if float(target) <= 0:
            return JSONResponse({"ok": False, "error": "target must be positive"}, status_code=400)

        db_path = _repo_path(settings.live_trade_db_path)
        live_db = LiveTradeDb(db_path)
        live_db.init()
        latest = _latest_live_order_by_symbol().get(symbol)
        broker = _build_broker_for_client(0)
        try:
            updated = broker.update_target_for_symbol(symbol, float(target), auto_bind=True)
            remaining_orders = _remaining_open_orders_for_symbol(broker, symbol)
        except Exception as exc:
            try:
                broker.ib.disconnect()
            except Exception:
                pass
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
        finally:
            try:
                broker.ib.disconnect()
            except Exception:
                pass

        if updated <= 0:
            return JSONResponse({"ok": False, "error": f"No target order found for {symbol}"}, status_code=404)

        lmt_orders = [row for row in remaining_orders if str(row.get("order_type", "")) == "LMT"]
        if not lmt_orders:
            return JSONResponse({"ok": False, "error": f"No live target order remained for {symbol} after update"}, status_code=409)

        applied_target = float(lmt_orders[0].get("limit_price") or target)
        if latest is not None:
            live_db.update_order_target(
                order_ref=str(latest.get("order_ref", "") or ""),
                target=applied_target,
            )
        _record_trade_action(
            db_path=db_path,
            symbol=symbol,
            strategy=str((latest or {}).get("strategy", "unknown") or "unknown"),
            side=str((latest or {}).get("side", "") or ""),
            qty=int((latest or {}).get("qty", 0) or 0),
            order_ref=str((latest or {}).get("order_ref", "") or ""),
            action_type="update_target",
            action_time=_now_et().isoformat(),
            note=f"{note}|target={applied_target}",
            cancelled_orders=0,
        )
        _build_notifier().alert(
            "\n".join(
                [
                    f"Target Updated: {symbol}",
                    f"Action: update_target",
                    f"New Target: {applied_target:.2f}",
                    f"Order Ref: {str((latest or {}).get('order_ref', '') or '')}",
                ]
            )
        )
        return JSONResponse({"ok": True, "symbol": symbol, "target": applied_target, "action_type": "update_target"})

    return app

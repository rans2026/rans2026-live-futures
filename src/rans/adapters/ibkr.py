from __future__ import annotations

import collections
from decimal import Decimal, ROUND_HALF_UP
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import time as _time

import pytz
from ib_insync import ContFuture, Future, IB, Contract, LimitOrder, MarketOrder, Order, Stock, StopOrder

from rans.core.interfaces import Broker
from rans.adapters.futures_contracts import FUTURES_CONTRACT_SPECS, get_futures_contract_spec
from rans.domain.models import Candle, Position, TradeIntent

logger = logging.getLogger(__name__)


def _debug_enabled() -> bool:
    raw = os.getenv("DEBUG", "")
    return raw.strip().lower() in {"1", "true", "yes", "on"}


class IbkrBroker(Broker):
    def __init__(
        self,
        host: str,
        port: int,
        client_id: int,
        tz_name: str,
        client_id_fallback_attempts: int = 10,
        bar_size_minutes: int = 15,
        recent_history_duration: str = "30 D",
        cache_enabled: bool = False,
        cache_dir: str | Path = "runtime/market_data_cache",
        cache_ttl_seconds: int = 3600,
        pacing_delay_seconds: float = 0.4,
        reconnect_max_wait_seconds: int = 120,
    ) -> None:
        self.host = host
        self.port = port
        self.client_id = client_id
        self.client_id_fallback_attempts = client_id_fallback_attempts
        self.bar_size_minutes = bar_size_minutes
        self.recent_history_duration = recent_history_duration
        self.tz = pytz.timezone(tz_name)
        self.cache_enabled = cache_enabled
        self.cache_dir = Path(cache_dir)
        self.cache_ttl_seconds = cache_ttl_seconds
        self.ib = IB()
        self._pacing_delay_seconds: float = float(pacing_delay_seconds)
        self._request_timestamps: collections.deque[float] = collections.deque()
        self._PACING_WINDOW_SECONDS: int = 600   # 10-minute rolling window
        self._PACING_WINDOW_MAX_REQUESTS: int = 50
        self._PACING_SLOW_DELAY: float = 1.5
        self._data_farm_ok: bool = True
        self.ib.errorEvent += self._on_ib_error
        self._reconnect_failures: int = 0
        self._reconnect_max_wait: int = int(reconnect_max_wait_seconds)

    def _pace_request(self) -> None:
        """Sleep to respect IBKR pacing limits and track the rolling request window.

        Uses the base delay normally. Auto-escalates to 1.5s when >50 requests
        have been made in the last 10 minutes, which is approaching IBKR's
        identical-request pacing threshold.
        """
        now = _time.monotonic()
        cutoff = now - self._PACING_WINDOW_SECONDS
        while self._request_timestamps and self._request_timestamps[0] < cutoff:
            self._request_timestamps.popleft()

        if len(self._request_timestamps) >= self._PACING_WINDOW_MAX_REQUESTS:
            delay = self._PACING_SLOW_DELAY
            logger.warning(
                "IB pacing: %d requests in 10-min window — auto-slowing to %.1fs",
                len(self._request_timestamps),
                delay,
            )
        else:
            delay = self._pacing_delay_seconds

        self._request_timestamps.append(now)
        if _debug_enabled():
            logger.debug(
                "IB pacing sleep: delay=%.2fs requests_in_window=%d window_seconds=%d",
                delay,
                len(self._request_timestamps),
                self._PACING_WINDOW_SECONDS,
            )
        self.ib.sleep(delay)

    def _on_ib_error(self, _reqId: int, errorCode: int, errorString: str, _contract) -> None:
        """Handle IB error events emitted by ib_insync on the errorEvent signal.

        Critical codes:
          1100, 2110 — data farm / TWS disconnected  → pause candle fetches
          1101, 1102 — reconnected                   → resume candle fetches
          162        — historical data pacing         → already handled by _pace_request
          2104, 2106, 2107, 2158 — routine farm info  → suppress
        """
        # Disconnects
        if errorCode in (1100, 2110):
            logger.error("IB disconnect [%d]: %s — pausing candle fetches", errorCode, errorString)
            self._data_farm_ok = False
        # Reconnects
        elif errorCode in (1101, 1102):
            logger.info("IB reconnected [%d]: %s — resuming candle fetches", errorCode, errorString)
            self._data_farm_ok = True
        # Pacing violation — already rate-limited by _pace_request; just log
        elif errorCode == 162:
            logger.warning("IB pacing violation: %s", errorString)
        # Suppress routine info codes that fire every session startup
        elif errorCode in (2104, 2106, 2107, 2119, 2158):
            pass
        elif errorCode == 354 and "Delayed market data is available" in errorString:
            if _debug_enabled():
                logger.debug("IB delayed market data in use [%d]: %s", errorCode, errorString)
        elif errorCode == 10167 and "Displaying delayed market data" in errorString:
            if _debug_enabled():
                logger.debug("IB displaying delayed market data [%d]: %s", errorCode, errorString)
        else:
            logger.warning("IB error [%d]: %s", errorCode, errorString)

    @staticmethod
    def _clean_ref_token(value: str) -> str:
        return "".join(ch if ch.isalnum() else "_" for ch in value.upper())

    def _build_order_ref(self, strategy: str, symbol: str, side: str) -> str:
        # Keep a compact, deterministic tag so IB/TWS logs can be filtered by bot orders.
        strategy_token = self._clean_ref_token(strategy)[:18]
        symbol_token = self._clean_ref_token(symbol)[:8]
        side_token = self._clean_ref_token(side)[:4]
        raw = f"{strategy}:{symbol}:{side}"
        suffix = hashlib.md5(raw.encode("utf-8")).hexdigest()[:6]
        return f"RANS_{strategy_token}_{symbol_token}_{side_token}_{suffix}"[:45]

    def _ensure_connected(self) -> None:
        if not self.ib.isConnected():
            # Apply exponential backoff before attempting so TWS startup (e.g. 8 AM
            # VM restart) doesn't get flooded while IB Gateway is loading data farms.
            if self._reconnect_failures > 0:
                delay = min(2 ** self._reconnect_failures * 1.5, self._reconnect_max_wait)
                log = logger.debug if self._reconnect_failures > 1 else logger.warning
                log(
                    "IB reconnect attempt %d — waiting %.0fs before connecting (max %ds)",
                    self._reconnect_failures + 1,
                    delay,
                    self._reconnect_max_wait,
                )
                self.ib.sleep(delay)

            last_error: Exception | None = None
            for offset in range(self.client_id_fallback_attempts + 1):
                candidate = self.client_id + offset
                try:
                    if _debug_enabled():
                        logger.debug(
                            "IB connect attempt: host=%s port=%s requested_client_id=%d candidate_client_id=%d",
                            self.host,
                            self.port,
                            self.client_id,
                            candidate,
                        )
                    self.ib.connect(self.host, self.port, clientId=candidate)
                    if candidate != self.client_id:
                        logger.warning(
                            "Requested IB clientId %d in use; connected with fallback clientId %d",
                            self.client_id,
                            candidate,
                        )
                    self.client_id = candidate
                    if self._reconnect_failures > 0:
                        logger.info(
                            "IB reconnected after %d attempt(s)", self._reconnect_failures + 1
                        )
                    self._reconnect_failures = 0
                    return
                except Exception as exc:  # pragma: no cover
                    last_error = exc
                    if _debug_enabled():
                        logger.debug(
                            "IB connect failure: candidate_client_id=%d error=%s",
                            candidate,
                            exc,
                        )
                    msg = str(exc).lower()
                    if "client id is already in use" not in msg and "clientid" not in msg:
                        break
            self._reconnect_failures += 1
            if last_error is not None:
                raise last_error

    def _is_futures_symbol(self, symbol: str) -> bool:
        return str(symbol or "").strip().upper() in FUTURES_CONTRACT_SPECS

    def _round_price_to_tick(self, symbol: str, price: float) -> float:
        if not self._is_futures_symbol(symbol):
            return float(price)
        tick = Decimal(str(get_futures_contract_spec(symbol).tick_size))
        value = Decimal(str(float(price)))
        rounded = (value / tick).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * tick
        return float(rounded)

    def _normalize_position_avg_price(self, symbol: str, avg_cost: float) -> float:
        if not self._is_futures_symbol(symbol):
            return float(avg_cost)
        spec = get_futures_contract_spec(symbol)
        if float(spec.multiplier) <= 0:
            return float(avg_cost)
        return float(avg_cost) / float(spec.multiplier)

    def _position_pnl_multiplier(self, symbol: str) -> float:
        if not self._is_futures_symbol(symbol):
            return 1.0
        spec = get_futures_contract_spec(symbol)
        return float(spec.multiplier) if float(spec.multiplier) > 0 else 1.0

    @staticmethod
    def _best_ticker_price(ticker) -> float | None:
        try:
            market_price = ticker.marketPrice()
            if market_price is not None and float(market_price) > 0:
                return float(market_price)
        except Exception:
            pass
        for attr in ("last", "close", "bid", "ask"):
            try:
                value = getattr(ticker, attr, None)
                if value is not None and float(value) > 0:
                    return float(value)
            except Exception:
                continue
        return None

    def _contract(self, symbol: str) -> Contract:
        if self._is_futures_symbol(symbol):
            return self._futures_contract(symbol)
        c = Stock(symbol, "SMART", "USD")
        self.ib.qualifyContracts(c)
        return c

    def _market_data_contract(self, contract: Contract) -> Contract:
        symbol = str(getattr(contract, "symbol", "") or "")
        if self._is_futures_symbol(symbol):
            return self._futures_contract(symbol)
        return contract

    def _futures_contract(self, symbol: str) -> Contract:
        spec = get_futures_contract_spec(symbol)
        c = ContFuture(spec.symbol, spec.exchange)
        self.ib.qualifyContracts(c)
        return c

    def _futures_quarter_contract(self, symbol: str, contract_month: str) -> Contract:
        spec = get_futures_contract_spec(symbol)
        c = Future(
            symbol=spec.symbol,
            lastTradeDateOrContractMonth=contract_month,
            exchange=spec.exchange,
            currency=spec.currency,
            includeExpired=True,
        )
        self.ib.qualifyContracts(c)
        return c

    @staticmethod
    def _quarter_contract_months_between(start_dt: datetime, end_dt: datetime) -> list[str]:
        quarter_months = (3, 6, 9, 12)
        out: list[str] = []
        year = start_dt.year - 1
        while year <= end_dt.year + 1:
            for month in quarter_months:
                out.append(f"{year:04d}{month:02d}")
            year += 1
        return sorted(set(out))

    @staticmethod
    def _quarter_coverage_window(contract_month: str) -> tuple[datetime, datetime]:
        year = int(contract_month[:4])
        month = int(contract_month[4:6])
        coverage_end = datetime(year, month, 1)
        if month == 3:
            coverage_start = datetime(year - 1, 12, 1)
        else:
            coverage_start = datetime(year, month - 3, 1)
        return coverage_start, coverage_end

    def _cache_key(
        self,
        symbol: str,
        duration_str: str,
        use_rth: bool,
        bar_size_minutes: int,
    ) -> str:
        payload = f"{symbol}|{duration_str}|{use_rth}|{bar_size_minutes}|{self.tz.zone}"
        return hashlib.md5(payload.encode("utf-8")).hexdigest()

    def _cache_file(
        self,
        symbol: str,
        duration_str: str,
        use_rth: bool,
        bar_size_minutes: int,
    ) -> Path:
        key = self._cache_key(symbol, duration_str, use_rth, bar_size_minutes)
        safe_symbol = "".join(ch if ch.isalnum() else "_" for ch in symbol.upper())
        return self.cache_dir / f"{safe_symbol}_{bar_size_minutes}m_{key}.json"

    def _load_cached_candles(
        self,
        symbol: str,
        duration_str: str,
        use_rth: bool,
        bar_size_minutes: int,
        allow_stale: bool = False,
    ) -> list[Candle] | None:
        if not self.cache_enabled:
            return None
        path = self._cache_file(symbol, duration_str, use_rth, bar_size_minutes)
        if not path.exists():
            return None
        try:
            with path.open("r", encoding="utf-8") as f:
                payload = json.load(f)
            fetched_at = float(payload.get("fetched_at", 0))
            age_seconds = datetime.now().timestamp() - fetched_at
            if not allow_stale and age_seconds > float(self.cache_ttl_seconds):
                return None
            rows = payload.get("candles", [])
            # Treat empty payload as cache miss; avoids persistent "no data" poisoning.
            if not rows:
                return None
            out: list[Candle] = []
            for r in rows:
                ts = datetime.fromisoformat(r["timestamp"])
                if ts.tzinfo is None:
                    ts = self.tz.localize(ts)
                else:
                    ts = ts.astimezone(self.tz)
                out.append(
                    Candle(
                        symbol=symbol,
                        timestamp=ts,
                        open=float(r["open"]),
                        high=float(r["high"]),
                        low=float(r["low"]),
                        close=float(r["close"]),
                        volume=float(r["volume"]),
                    )
                )
            return out
        except Exception:
            logger.warning("Ignoring invalid cache file: %s", path)
            return None

    @staticmethod
    def _duration_to_days(duration_str: str) -> int | None:
        raw = (duration_str or "").strip().upper()
        if not raw:
            return None
        m = re.fullmatch(r"(\d+)\s*([DWMY])", raw)
        if not m:
            parts = raw.split()
            if len(parts) == 2 and parts[0].isdigit():
                m = re.fullmatch(r"(\d+)([DWMY])", f"{parts[0]}{parts[1][0]}")
        if not m:
            return None
        qty = int(m.group(1))
        unit = m.group(2)
        if unit == "D":
            return qty
        if unit == "W":
            return qty * 7
        if unit == "M":
            return qty * 30
        if unit == "Y":
            return qty * 365
        return None

    @staticmethod
    def _chunk_days_for_bar_size(bar_size_minutes: int) -> int:
        if bar_size_minutes >= 1440:
            return 365
        if bar_size_minutes >= 60:
            return 365
        if bar_size_minutes >= 15:
            return 180
        return 90

    @staticmethod
    def _duration_from_days(days: int) -> str:
        if days % 365 == 0 and days >= 365:
            return f"{days // 365} Y"
        return f"{days} D"

    @staticmethod
    def _dedupe_candles(candles: list[Candle]) -> list[Candle]:
        by_ts: dict[datetime, Candle] = {}
        for candle in candles:
            by_ts[candle.timestamp] = candle
        return [by_ts[ts] for ts in sorted(by_ts.keys())]

    @staticmethod
    def _ibkr_utc_datetime(value: datetime | str) -> datetime | str:
        if not isinstance(value, datetime):
            return value
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).strftime("%Y%m%d-%H:%M:%S")

    def _request_historical_data(
        self,
        contract: Contract,
        *,
        end_datetime: datetime | str,
        duration_str: str,
        use_rth: bool,
        bar_size_minutes: int,
        retries: int = 3,
    ):
        last_error: Exception | None = None
        for attempt in range(1, retries + 1):
            try:
                bars = self.ib.reqHistoricalData(
                    contract,
                    endDateTime=self._ibkr_utc_datetime(end_datetime),
                    durationStr=duration_str,
                    barSizeSetting="1 day" if bar_size_minutes >= 1440 else f"{bar_size_minutes} mins",
                    whatToShow="TRADES",
                    useRTH=use_rth,
                    formatDate=1,
                )
                self._pace_request()
                if bars:
                    return bars
            except Exception as exc:
                last_error = exc
                logger.warning(
                    "Historical fetch failed for %s (%s, end=%s, attempt %s/%s): %s",
                    getattr(contract, "symbol", "?"),
                    duration_str,
                    end_datetime,
                    attempt,
                    retries,
                    exc,
                )
            self.ib.sleep(min(1.5 * attempt, 5.0))
        if last_error is not None:
            raise last_error
        return []

    def _parse_ib_bars(self, symbol: str, bars) -> list[Candle]:
        parsed: list[Candle] = []
        for b in bars:
            raw_ts = b.date
            if isinstance(raw_ts, date) and not isinstance(raw_ts, datetime):
                ts = self.tz.localize(datetime.combine(raw_ts, time(0, 0)))
            else:
                ts = raw_ts
                if ts.tzinfo is None:
                    ts = self.tz.localize(ts)
                else:
                    ts = ts.astimezone(self.tz)
            parsed.append(
                Candle(
                    symbol=symbol,
                    timestamp=ts,
                    open=float(b.open),
                    high=float(b.high),
                    low=float(b.low),
                    close=float(b.close),
                    volume=float(b.volume),
                )
            )
        return parsed

    def _store_cached_candles(
        self,
        symbol: str,
        duration_str: str,
        use_rth: bool,
        bar_size_minutes: int,
        candles: list[Candle],
    ) -> None:
        if not self.cache_enabled:
            return
        # Do not persist empty responses; they are usually transient HMDS/API issues.
        if not candles:
            return
        path = self._cache_file(symbol, duration_str, use_rth, bar_size_minutes)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "fetched_at": datetime.now().timestamp(),
            "symbol": symbol,
            "duration_str": duration_str,
            "use_rth": use_rth,
            "bar_size_minutes": bar_size_minutes,
            "candles": [
                {
                    "timestamp": c.timestamp.isoformat(),
                    "open": c.open,
                    "high": c.high,
                    "low": c.low,
                    "close": c.close,
                    "volume": c.volume,
                }
                for c in candles
            ],
        }
        with path.open("w", encoding="utf-8") as f:
            json.dump(payload, f)

    def account_equity(self) -> float:
        self._ensure_connected()
        # Use synchronized account values first to avoid opening repeated
        # account-summary subscriptions (can trigger IB error 322).
        values = self.ib.accountValues()
        for row in values:
            if row.tag == "NetLiquidation" and (not getattr(row, "currency", "") or row.currency == "USD"):
                return float(row.value)

        # Fallback for sessions where account values are not yet available.
        summary = self.ib.accountSummary()
        for row in summary:
            if row.tag == "NetLiquidation" and (not getattr(row, "currency", "") or row.currency == "USD"):
                return float(row.value)
        raise RuntimeError("NetLiquidation not found in IB account summary")

    def buying_power(self) -> float:
        self._ensure_connected()
        for row in self.ib.accountValues():
            if row.tag in ("BuyingPower", "AvailableFunds") and row.currency == "USD":
                return float(row.value)
        raise RuntimeError("BuyingPower not found in account values")

    def fetch_recent_candles(
        self,
        symbol: str,
        lookback_bars: int,
        bar_size_minutes: int | None = None,
    ) -> list[Candle]:
        if not self._data_farm_ok:
            logger.warning("Skipping fetch_recent_candles for %s — data farm disconnected", symbol)
            return []
        requested_bar_size = self.bar_size_minutes if bar_size_minutes is None else int(bar_size_minutes)
        fetch = self.fetch_historical_futures_candles if self._is_futures_symbol(symbol) else self.fetch_historical_candles
        bars = fetch(
            symbol=symbol,
            duration_str=self.recent_history_duration,
            use_rth=True,
            bar_size_minutes=requested_bar_size,
            prefer_cache=False,
        )
        return bars[-lookback_bars:]

    def fetch_daily_candles(self, symbol: str, lookback_days: int) -> list[Candle]:
        if not self._data_farm_ok:
            logger.warning("Skipping fetch_daily_candles for %s — data farm disconnected", symbol)
            return []
        fetch = self.fetch_historical_futures_candles if self._is_futures_symbol(symbol) else self.fetch_historical_candles
        bars = fetch(
            symbol=symbol,
            duration_str="1 Y",
            use_rth=True,
            bar_size_minutes=1440,
        )
        return bars[-lookback_days:]

    def fetch_historical_candles(
        self,
        symbol: str,
        duration_str: str = "5 D",
        use_rth: bool = True,
        bar_size_minutes: int = 15,
        prefer_cache: bool = True,
    ) -> list[Candle]:
        cached = None
        if prefer_cache:
            cached = self._load_cached_candles(symbol, duration_str, use_rth, bar_size_minutes)
        if cached is not None:
            return cached
        self._ensure_connected()
        contract = self._contract(symbol)
        requested_days = self._duration_to_days(duration_str)
        try:
            if requested_days is not None and requested_days > self._chunk_days_for_bar_size(bar_size_minutes):
                all_candles: list[Candle] = []
                remaining_days = requested_days
                end_dt = datetime.now(self.tz)
                chunk_days = self._chunk_days_for_bar_size(bar_size_minutes)
                while remaining_days > 0:
                    current_chunk_days = min(chunk_days, remaining_days)
                    chunk_duration = self._duration_from_days(current_chunk_days)
                    bars = self._request_historical_data(
                        contract,
                        end_datetime=end_dt,
                        duration_str=chunk_duration,
                        use_rth=use_rth,
                        bar_size_minutes=bar_size_minutes,
                    )
                    parsed_chunk = self._parse_ib_bars(symbol, bars)
                    if not parsed_chunk:
                        raise RuntimeError(
                            f"No historical data returned for {symbol} chunk {chunk_duration} ending {end_dt.isoformat()}"
                        )
                    all_candles.extend(parsed_chunk)
                    oldest = min(c.timestamp for c in parsed_chunk)
                    end_dt = oldest - timedelta(seconds=1)
                    remaining_days -= current_chunk_days
                    self.ib.sleep(0.2)
                parsed = self._dedupe_candles(all_candles)
            else:
                bars = self._request_historical_data(
                    contract,
                    end_datetime="",
                    duration_str=duration_str,
                    use_rth=use_rth,
                    bar_size_minutes=bar_size_minutes,
                )
                parsed = self._parse_ib_bars(symbol, bars)
            self._store_cached_candles(symbol, duration_str, use_rth, bar_size_minutes, parsed)
            return parsed
        except Exception as exc:
            stale = self._load_cached_candles(symbol, duration_str, use_rth, bar_size_minutes, allow_stale=True)
            if stale:
                logger.warning(
                    "Using stale historical cache for %s (%s, %sm) after fetch failure: %s",
                    symbol,
                    duration_str,
                    bar_size_minutes,
                    exc,
                )
                return stale
            raise

    def fetch_historical_futures_candles(
        self,
        symbol: str,
        duration_str: str = "5 D",
        use_rth: bool = True,
        bar_size_minutes: int = 15,
        prefer_cache: bool = True,
    ) -> list[Candle]:
        cache_symbol = f"FUT:{symbol.upper()}"
        cached = None
        if prefer_cache:
            cached = self._load_cached_candles(cache_symbol, duration_str, use_rth, bar_size_minutes)
        if cached is not None:
            return [
                Candle(
                    symbol=symbol.upper(),
                    timestamp=c.timestamp,
                    open=c.open,
                    high=c.high,
                    low=c.low,
                    close=c.close,
                    volume=c.volume,
                )
                for c in cached
            ]
        self._ensure_connected()
        requested_days = self._duration_to_days(duration_str)
        try:
            if requested_days is not None and requested_days > self._chunk_days_for_bar_size(bar_size_minutes):
                end_dt = datetime.now(self.tz)
                start_dt = end_dt - timedelta(days=requested_days)
                all_candles: list[Candle] = []
                for contract_month in self._quarter_contract_months_between(start_dt, end_dt):
                    window_start_naive, window_end_naive = self._quarter_coverage_window(contract_month)
                    window_start = self.tz.localize(window_start_naive)
                    window_end = self.tz.localize(window_end_naive)
                    effective_start = max(window_start, start_dt)
                    effective_end = min(window_end, end_dt)
                    if effective_start >= effective_end:
                        continue
                    contract = self._futures_quarter_contract(symbol, contract_month)
                    days = max(30, (effective_end - effective_start).days + 10)
                    bars = self._request_historical_data(
                        contract,
                        end_datetime=effective_end,
                        duration_str=f"{days} D",
                        use_rth=use_rth,
                        bar_size_minutes=bar_size_minutes,
                    )
                    parsed_chunk = self._parse_ib_bars(symbol.upper(), bars)
                    if not parsed_chunk:
                        continue
                    filtered = [c for c in parsed_chunk if effective_start <= c.timestamp < effective_end]
                    all_candles.extend(filtered)
                    self.ib.sleep(0.2)
                parsed = self._dedupe_candles(all_candles)
            else:
                contract = self._futures_contract(symbol)
                bars = self._request_historical_data(
                    contract,
                    end_datetime="",
                    duration_str=duration_str,
                    use_rth=use_rth,
                    bar_size_minutes=bar_size_minutes,
                )
                parsed = self._parse_ib_bars(symbol.upper(), bars)
            self._store_cached_candles(cache_symbol, duration_str, use_rth, bar_size_minutes, parsed)
            return parsed
        except Exception as exc:
            stale = self._load_cached_candles(
                cache_symbol,
                duration_str,
                use_rth,
                bar_size_minutes,
                allow_stale=True,
            )
            if stale:
                logger.warning(
                    "Using stale futures historical cache for %s (%s, %sm) after fetch failure: %s",
                    symbol,
                    duration_str,
                    bar_size_minutes,
                    exc,
                )
                return [
                    Candle(
                        symbol=symbol.upper(),
                        timestamp=c.timestamp,
                        open=c.open,
                        high=c.high,
                        low=c.low,
                        close=c.close,
                        volume=c.volume,
                    )
                    for c in stale
                ]
            raise

    def place_entry_with_brackets(self, intent: TradeIntent) -> tuple[str, str]:
        """Place a bracket order. Returns (order_id, order_ref)."""
        self._ensure_connected()
        if intent.quantity <= 0:
            raise ValueError("quantity must be > 0")

        contract = self._contract(intent.symbol)
        if intent.side not in {"BUY", "SELL"}:
            raise ValueError("intent.side must be BUY or SELL")
        exit_side = "SELL" if intent.side == "BUY" else "BUY"
        order_ref = self._build_order_ref(intent.strategy, intent.symbol, intent.side)

        def _place_single_bracket(qty: int, target_price: float, ref_suffix: str = "") -> int:
            ref = f"{order_ref}{ref_suffix}"[:45]
            parent_id = self.ib.client.getReqId()
            parent = MarketOrder(intent.side, qty, orderId=parent_id, transmit=False)
            parent.orderRef = ref
            parent.tif = "GTC"
            rounded_target_price = self._round_price_to_tick(intent.symbol, target_price)
            rounded_stop_price = self._round_price_to_tick(intent.symbol, float(intent.stop_loss))

            take_profit = LimitOrder(
                exit_side,
                qty,
                rounded_target_price,
                parentId=parent_id,
                orderId=self.ib.client.getReqId(),
                transmit=False,
            )
            take_profit.orderRef = ref
            take_profit.tif = "GTC"
            stop_loss = StopOrder(
                exit_side,
                qty,
                rounded_stop_price,
                parentId=parent_id,
                orderId=self.ib.client.getReqId(),
                transmit=True,
            )
            stop_loss.orderRef = ref
            stop_loss.tif = "GTC"

            self.ib.placeOrder(contract, parent)
            self.ib.placeOrder(contract, take_profit)
            self.ib.placeOrder(contract, stop_loss)
            return parent_id

        parent_id = _place_single_bracket(intent.quantity, float(intent.target))
        return str(parent_id), order_ref

    def cancel_all_orders_for_symbol(self, symbol: str, *, auto_bind: bool = False) -> int:
        """Cancel all open orders for the symbol. Returns count cancelled."""
        self._ensure_connected()
        if auto_bind:
            try:
                self.ib.reqAutoOpenOrders(True)
            except Exception:
                pass
            try:
                self.ib.reqAllOpenOrders()
            except Exception:
                pass
            self.ib.sleep(0.75)
        cancelled = 0
        for trade in self.ib.openTrades():
            if trade.contract.symbol == symbol:
                self.ib.cancelOrder(trade.order)
                cancelled += 1
        if cancelled:
            self.ib.sleep(1.0)  # let cancels propagate before the market close order
        logger.info("Cancelled %d open orders for %s", cancelled, symbol)
        return cancelled

    def close_position_market(self, symbol: str, *, order_ref: str | None = None) -> None:
        self._ensure_connected()
        contract = self._contract(symbol)
        for p in self.ib.positions():
            if p.contract.symbol == symbol and p.position != 0:
                action = "SELL" if p.position > 0 else "BUY"
                order = MarketOrder(action, int(abs(p.position)))
                order.orderRef = str(order_ref or self._build_order_ref("force_exit", symbol, action))
                self.ib.placeOrder(contract, order)

    def update_stop_loss_for_symbol(self, symbol: str, new_stop: float) -> bool:
        self._ensure_connected()
        updated = False
        for trade in self.ib.openTrades():
            if trade.contract.symbol != symbol:
                continue
            order = trade.order
            if order.orderType not in {"STP", "STP LMT"}:
                continue
            order.auxPrice = self._round_price_to_tick(symbol, float(new_stop))
            self.ib.placeOrder(trade.contract, order)
            updated = True
        if updated:
            logger.info("Updated live stop for %s to %.4f", symbol, float(new_stop))
        return updated

    def update_target_for_symbol(self, symbol: str, new_target: float, *, auto_bind: bool = False) -> int:
        self._ensure_connected()
        if auto_bind:
            try:
                self.ib.reqAutoOpenOrders(True)
            except Exception:
                pass
            try:
                self.ib.reqAllOpenOrders()
            except Exception:
                pass
            self.ib.sleep(0.75)
        updated = 0
        rounded_target = self._round_price_to_tick(symbol, float(new_target))
        for trade in self.ib.openTrades():
            if trade.contract.symbol != symbol:
                continue
            order = trade.order
            if order.orderType != "LMT":
                continue
            order.lmtPrice = rounded_target
            self.ib.placeOrder(trade.contract, order)
            updated += 1
        if updated:
            self.ib.sleep(0.75)
            logger.info("Updated live target for %s to %.4f", symbol, float(rounded_target))
        return updated

    def current_stop_for_symbol(self, symbol: str) -> float | None:
        self._ensure_connected()
        for trade in self.ib.openTrades():
            if trade.contract.symbol != symbol:
                continue
            order = trade.order
            if order.orderType in {"STP", "STP LMT"} and getattr(order, "auxPrice", 0):
                return float(order.auxPrice)
        return None

    def open_positions(self) -> list[Position]:
        self._ensure_connected()
        out: list[Position] = []
        for p in self.ib.positions():
            if p.position == 0:
                continue
            out.append(
                Position(
                    symbol=p.contract.symbol,
                    quantity=int(p.position),
                    avg_price=self._normalize_position_avg_price(p.contract.symbol, float(p.avgCost)),
                    opened_at=None,
                )
            )
        return out

    def list_open_orders(self) -> list[dict]:
        self._ensure_connected()
        out: list[dict] = []
        for trade in self.ib.openTrades():
            order = trade.order
            contract = trade.contract
            status = trade.orderStatus
            out.append(
                {
                    "order_id": int(order.orderId),
                    "symbol": contract.symbol,
                    "action": order.action,
                    "order_type": order.orderType,
                    "quantity": float(order.totalQuantity),
                    "limit_price": float(order.lmtPrice) if getattr(order, "lmtPrice", 0) else None,
                    "stop_price": float(order.auxPrice) if getattr(order, "auxPrice", 0) else None,
                    "status": status.status,
                    "order_ref": getattr(order, "orderRef", "") or "",
                }
            )
        return out

    def list_executions(self) -> list[dict]:
        self._ensure_connected()
        out: list[dict] = []
        for fill in self.ib.reqExecutions():
            exec_time = fill.execution.time
            if exec_time.tzinfo is None:
                exec_time = exec_time.replace(tzinfo=self.tz)
            else:
                exec_time = exec_time.astimezone(self.tz)
            out.append(
                {
                    "exec_id": str(fill.execution.execId),
                    "symbol": str(fill.contract.symbol),
                    "side": str(fill.execution.side).upper(),
                    "shares": float(fill.execution.shares),
                    "price": float(fill.execution.price),
                    "time": exec_time.isoformat(),
                    "order_id": int(fill.execution.orderId),
                    "perm_id": int(fill.execution.permId),
                    "client_id": int(fill.execution.clientId),
                    "exchange": str(fill.execution.exchange),
                    "account": str(fill.execution.acctNumber),
                    "order_ref": str(getattr(fill.execution, "orderRef", "") or ""),
                }
            )
        return out

    def list_executions_since(self, since_dt: datetime) -> list[dict]:
        """Return fills from since_dt onwards using ExecutionFilter.

        Unlike list_executions(), this crosses TWS session boundaries, so it
        returns fills from previous sessions (e.g. yesterday's EOD liquidations
        or SL/TP fills that fired while RANS was disconnected).
        """
        from ib_insync import ExecutionFilter
        self._ensure_connected()
        if since_dt.tzinfo is None:
            since_dt = self.tz.localize(since_dt)
        since_str = since_dt.astimezone(timezone.utc).strftime("%Y%m%d-%H:%M:%S")
        raw = self.ib.reqExecutions(ExecutionFilter(time=since_str))
        out: list[dict] = []
        for fill in raw:
            exec_time = fill.execution.time
            if exec_time.tzinfo is None:
                exec_time = exec_time.replace(tzinfo=self.tz)
            else:
                exec_time = exec_time.astimezone(self.tz)
            order_ref = str(getattr(fill.execution, "orderRef", "") or "")
            if not order_ref:
                logger.warning(
                    "Startup fill sync: fill %s for %s has no order_ref "
                    "(TWS-generated close, not tracked by RANS)",
                    fill.execution.execId,
                    fill.contract.symbol,
                )
            out.append(
                {
                    "exec_id": str(fill.execution.execId),
                    "symbol": str(fill.contract.symbol),
                    "side": str(fill.execution.side).upper(),
                    "shares": float(fill.execution.shares),
                    "price": float(fill.execution.price),
                    "time": exec_time.isoformat(),
                    "order_id": int(fill.execution.orderId),
                    "perm_id": int(fill.execution.permId),
                    "client_id": int(fill.execution.clientId),
                    "exchange": str(fill.execution.exchange),
                    "account": str(fill.execution.acctNumber),
                    "order_ref": order_ref,
                }
            )
        return out

    def list_positions_detailed(self) -> list[dict]:
        self._ensure_connected()

        open_order_by_symbol: dict[str, dict] = {}
        for trade in self.ib.openTrades():
            order = trade.order
            symbol = trade.contract.symbol
            bucket = open_order_by_symbol.setdefault(symbol, {"sl": None, "target": None, "order_refs": set()})
            if order.orderType in {"STP", "STP LMT"}:
                bucket["sl"] = float(order.auxPrice) if getattr(order, "auxPrice", 0) else None
            elif order.orderType == "LMT":
                bucket["target"] = float(order.lmtPrice) if getattr(order, "lmtPrice", 0) else None
            order_ref = getattr(order, "orderRef", "") or ""
            if order_ref:
                bucket["order_refs"].add(order_ref)

        open_time_by_symbol: dict[str, datetime] = {}
        try:
            executions = self.ib.reqExecutions()
            position_by_symbol = {p.contract.symbol: p.position for p in self.ib.portfolio() if p.position != 0}
            for fill in executions:
                sym = fill.contract.symbol
                side = fill.execution.side.upper()
                pos = position_by_symbol.get(sym, 0)
                if pos > 0 and side != "BOT":
                    continue
                if pos < 0 and side != "SLD":
                    continue
                t = fill.execution.time
                if t.tzinfo is None:
                    t = self.tz.localize(t)
                else:
                    t = t.astimezone(self.tz)
                prev = open_time_by_symbol.get(sym)
                if prev is None or t < prev:
                    open_time_by_symbol[sym] = t
        except Exception:  # pragma: no cover
            logger.warning("Could not fetch executions for open time lookup")

        live_price_by_symbol: dict[str, float] = {}
        try:
            contracts = [
                self._market_data_contract(p.contract)
                for p in self.ib.portfolio()
                if p.position != 0
            ]
            if contracts:
                tickers = self.ib.reqTickers(*contracts)
                for ticker in tickers:
                    symbol = str(getattr(getattr(ticker, "contract", None), "symbol", "") or "")
                    price = self._best_ticker_price(ticker)
                    if symbol and price is not None:
                        live_price_by_symbol[symbol] = price
        except Exception:  # pragma: no cover
            logger.warning("Could not fetch live ticker snapshot for positions")

        out: list[dict] = []
        for p in self.ib.portfolio():
            if p.position == 0:
                continue
            symbol = p.contract.symbol
            bracket = open_order_by_symbol.get(symbol, {"sl": None, "target": None, "order_refs": set()})
            entry_price = self._normalize_position_avg_price(symbol, float(p.averageCost))
            current_price = live_price_by_symbol.get(symbol)
            if current_price is None:
                current_price = float(p.marketPrice)
            unrealized_pnl = float(p.unrealizedPNL)
            if current_price is not None:
                unrealized_pnl = (
                    (float(current_price) - float(entry_price))
                    * float(p.position)
                    * self._position_pnl_multiplier(symbol)
                )
            out.append(
                {
                    "symbol": symbol,
                    "quantity": int(p.position),
                    "opened_at": open_time_by_symbol.get(symbol),
                    "entry_price": entry_price,
                    "stop_loss": bracket["sl"],
                    "target": bracket["target"],
                    "strategy_tags": ",".join(sorted(bracket.get("order_refs", set()))),
                    "current_price": float(current_price),
                    "unrealized_pnl": float(unrealized_pnl),
                }
            )
        return out

    def list_recent_fills(self, limit: int = 500) -> list[dict]:
        self._ensure_connected()
        fills = self.ib.reqExecutions()
        out: list[dict] = []
        for fill in fills[-limit:]:
            t = fill.execution.time
            if isinstance(t, datetime):
                if t.tzinfo is None:
                    t = self.tz.localize(t)
                else:
                    t = t.astimezone(self.tz)
                ts = t.isoformat()
            else:
                ts = str(t)
            out.append(
                {
                    "symbol": fill.contract.symbol,
                    "side": fill.execution.side.upper(),
                    "shares": int(fill.execution.shares),
                    "price": float(fill.execution.price),
                    "time": ts,
                    "exec_id": fill.execution.execId,
                    "order_id": int(fill.execution.orderId),
                    "order_ref": getattr(fill.execution, "orderRef", "") or "",
                }
            )
        return out

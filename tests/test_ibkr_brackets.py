from __future__ import annotations

from types import SimpleNamespace

from rans.adapters.ibkr import IbkrBroker
from rans.domain.models import TradeIntent


class _DummyClient:
    def __init__(self) -> None:
        self._next = 100

    def getReqId(self) -> int:
        self._next += 1
        return self._next


class _DummyIb:
    def __init__(self) -> None:
        self.client = _DummyClient()
        self.orders: list[tuple[object, object]] = []
        self.cancelled: list[object] = []
        self.auto_bind_called = False
        self.req_all_open_orders_called = False

    def placeOrder(self, contract, order) -> None:
        self.orders.append((contract, order))

    def cancelOrder(self, order) -> None:
        self.cancelled.append(order)

    def reqAutoOpenOrders(self, autoBind=True) -> None:
        self.auto_bind_called = bool(autoBind)

    def reqAllOpenOrders(self) -> None:
        self.req_all_open_orders_called = True

    def openTrades(self):
        return []

    def sleep(self, _seconds: float) -> None:
        return None


def test_futures_bracket_prices_are_rounded_and_tif_is_explicit() -> None:
    broker = IbkrBroker(
        host="127.0.0.1",
        port=4002,
        client_id=101,
        tz_name="America/New_York",
    )
    broker._ensure_connected = lambda: None  # type: ignore[method-assign]
    broker._contract = lambda symbol: SimpleNamespace(symbol=symbol)  # type: ignore[method-assign]
    broker.ib = _DummyIb()  # type: ignore[assignment]

    intent = TradeIntent(
        symbol="MES",
        side="BUY",
        quantity=2,
        entry_price=6889.5,
        stop_loss=6873.35625,
        target=6921.7875,
        strategy="camarilla_squeeze_reversal",
        signal_time="2026-04-13T14:55:00-04:00",
        signal_note="test",
    )

    broker.place_entry_with_brackets(intent)

    assert len(broker.ib.orders) == 3
    _, parent = broker.ib.orders[0]
    _, take_profit = broker.ib.orders[1]
    _, stop_loss = broker.ib.orders[2]

    assert parent.tif == "GTC"
    assert take_profit.tif == "GTC"
    assert stop_loss.tif == "GTC"
    assert float(take_profit.lmtPrice) == 6921.75
    assert float(stop_loss.auxPrice) == 6873.25


def test_update_stop_rounds_to_futures_tick() -> None:
    broker = IbkrBroker(
        host="127.0.0.1",
        port=4002,
        client_id=101,
        tz_name="America/New_York",
    )
    broker._ensure_connected = lambda: None  # type: ignore[method-assign]
    trade = SimpleNamespace(
        contract=SimpleNamespace(symbol="MES"),
        order=SimpleNamespace(orderType="STP", auxPrice=0.0),
    )
    broker.ib = SimpleNamespace(
        openTrades=lambda: [trade],
        placeOrder=lambda contract, order: None,
    )

    updated = broker.update_stop_loss_for_symbol("MES", 6873.35625)

    assert updated is True
    assert float(trade.order.auxPrice) == 6873.25


def test_cancel_all_orders_auto_binds_before_cancel() -> None:
    broker = IbkrBroker(
        host="127.0.0.1",
        port=4002,
        client_id=101,
        tz_name="America/New_York",
    )
    broker._ensure_connected = lambda: None  # type: ignore[method-assign]
    dummy_ib = _DummyIb()
    trade = SimpleNamespace(
        contract=SimpleNamespace(symbol="MES"),
        order=SimpleNamespace(orderType="STP", auxPrice=0.0),
    )
    dummy_ib.openTrades = lambda: [trade]
    broker.ib = dummy_ib  # type: ignore[assignment]

    cancelled = broker.cancel_all_orders_for_symbol("MES", auto_bind=True)

    assert cancelled == 1
    assert dummy_ib.auto_bind_called is True
    assert dummy_ib.req_all_open_orders_called is True
    assert dummy_ib.cancelled == [trade.order]


def test_update_target_rounds_to_futures_tick_and_auto_binds() -> None:
    broker = IbkrBroker(
        host="127.0.0.1",
        port=4002,
        client_id=101,
        tz_name="America/New_York",
    )
    broker._ensure_connected = lambda: None  # type: ignore[method-assign]
    dummy_ib = _DummyIb()
    trade = SimpleNamespace(
        contract=SimpleNamespace(symbol="MES"),
        order=SimpleNamespace(orderType="LMT", lmtPrice=0.0),
    )
    dummy_ib.openTrades = lambda: [trade]
    broker.ib = dummy_ib  # type: ignore[assignment]

    updated = broker.update_target_for_symbol("MES", 6937.5375, auto_bind=True)

    assert updated == 1
    assert dummy_ib.auto_bind_called is True
    assert dummy_ib.req_all_open_orders_called is True
    assert float(trade.order.lmtPrice) == 6937.5

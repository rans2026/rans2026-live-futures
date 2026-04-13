"""
Minimal IBKR connectivity and order test — run locally to isolate GCP-vs-local issues.

Usage:
    # Connectivity + positions/orders check only (no trade):
    python scripts/test_ibkr_local.py --port 7497

    # Place a single PAPER test order (1 share, limit well below market so it won't fill):
    python scripts/test_ibkr_local.py --port 7497 --place-test-order --symbol AAPL

    # Live TWS:
    python scripts/test_ibkr_local.py --port 7496 --place-test-order --symbol AAPL
"""
from __future__ import annotations

import argparse
import logging
import sys

logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s %(levelname)-8s %(name)s - %(message)s",
)
logger = logging.getLogger("test_ibkr")

# Silence noisy ib_insync sub-loggers below WARNING for cleaner output
for name in ("ib_insync.client", "ib_insync.wrapper", "ib_insync.ib"):
    logging.getLogger(name).setLevel(logging.WARNING)


def run(host: str, port: int, client_id: int, symbol: str, place_order: bool) -> None:
    from ib_insync import IB, LimitOrder, Stock

    ib = IB()

    # ------------------------------------------------------------------ connect
    logger.info("Connecting to %s:%d (clientId=%d) ...", host, port, client_id)
    try:
        ib.connect(host, port, clientId=client_id, timeout=10)
    except Exception as exc:
        logger.error("Connection failed: %s", exc)
        sys.exit(1)
    logger.info("Connected. Server version: %s", ib.client.serverVersion())

    # ------------------------------------------------------------------ account equity
    logger.info("--- Account Values ---")
    values = ib.accountValues()
    net_liq = next(
        (v for v in values if v.tag == "NetLiquidation" and (not v.currency or v.currency == "USD")),
        None,
    )
    if net_liq:
        logger.info("NetLiquidation: $%s", net_liq.value)
    else:
        logger.warning("NetLiquidation not found in accountValues")

    # ------------------------------------------------------------------ positions (reqPositions)
    logger.info("--- Positions via ib.positions() ---")
    positions = ib.positions()
    if positions:
        for p in positions:
            logger.info("  %s qty=%s avgCost=%s", p.contract.symbol, p.position, p.avgCost)
    else:
        logger.warning("  No positions returned (may be empty cache if sync timed out)")

    # ------------------------------------------------------------------ portfolio (reqAccountUpdates)
    logger.info("--- Positions via ib.portfolio() ---")
    portfolio = [p for p in ib.portfolio() if p.position != 0]
    if portfolio:
        for p in portfolio:
            logger.info("  %s qty=%s avgCost=%s unrealizedPnl=%s", p.contract.symbol, p.position, p.averageCost, p.unrealizedPNL)
    else:
        logger.warning("  No portfolio items with non-zero position")

    # ------------------------------------------------------------------ open orders
    logger.info("--- Open Orders ---")
    orders = ib.openOrders()
    if orders:
        for o in orders:
            logger.info("  orderId=%s action=%s qty=%s type=%s", o.orderId, o.action, o.totalQuantity, o.orderType)
    else:
        logger.info("  No open orders")

    # ------------------------------------------------------------------ executions (reqExecutions)
    logger.info("--- Recent Executions (reqExecutions) ---")
    try:
        execs = ib.reqExecutions()
        logger.info("  Fetched %d execution(s)", len(execs))
        for ex in execs[-5:]:
            logger.info("  %s %s %s qty=%s @%s", ex.execution.time, ex.contract.symbol, ex.execution.side, ex.execution.shares, ex.execution.avgPrice)
    except Exception as exc:
        logger.error("  reqExecutions failed: %s", exc)

    # ------------------------------------------------------------------ optional test order
    if place_order:
        logger.info("--- Placing test LIMIT order for %s (well below market, unlikely to fill) ---", symbol)
        contract = Stock(symbol, "SMART", "USD")
        try:
            ib.qualifyContracts(contract)
            logger.info("  Contract qualified: %s", contract)
        except Exception as exc:
            logger.error("  qualifyContracts failed: %s", exc)
            ib.disconnect()
            return

        # Try real-time then delayed market data to get a reference price
        ticker = ib.reqMktData(contract, "", False, False)
        ib.sleep(3)
        mid = ticker.midpoint() or ticker.last or ticker.close
        if not mid or mid != mid:  # nan check
            logger.warning("  Real-time data unavailable (no subscription) — requesting delayed data")
            ib.cancelMktData(contract)
            ib.reqMarketDataType(3)   # switch to delayed
            ticker = ib.reqMktData(contract, "", False, False)
            ib.sleep(3)
            mid = ticker.midpoint() or ticker.last or ticker.close
        if not mid or mid != mid:
            logger.warning("  No market price available — using hardcoded fallback $1.00 to test order submission")
            mid = 2.0   # hardcoded fallback: $1 limit is well below any real stock, won't fill

        limit_price = round(mid * 0.50, 2)   # 50% of price — definitely won't fill
        logger.info("  Placing limit BUY 1 @ %s", limit_price)
        order = LimitOrder("BUY", 1, limit_price)
        order.orderRef = "RANS_LOCAL_TEST"
        trade = ib.placeOrder(contract, order)
        ib.sleep(2)
        logger.info("  Order status: %s orderId=%s", trade.orderStatus.status, trade.order.orderId)

        # Cancel immediately
        logger.info("  Cancelling test order ...")
        ib.cancelOrder(trade.order)
        ib.sleep(1)
        logger.info("  Cancel sent. Final status: %s", trade.orderStatus.status)

    ib.disconnect()
    logger.info("Disconnected. Done.")


def main() -> None:
    p = argparse.ArgumentParser(description="Local IBKR connectivity + order test")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=7497, help="TWS/Gateway port (7497=paper TWS, 7496=live TWS, 4002=paper GW)")
    p.add_argument("--client-id", type=int, default=999)
    p.add_argument("--symbol", default="AAPL", help="Symbol for test order")
    p.add_argument("--place-test-order", action="store_true", help="Place (and immediately cancel) a limit order")
    args = p.parse_args()
    run(args.host, args.port, args.client_id, args.symbol, args.place_test_order)


if __name__ == "__main__":
    main()

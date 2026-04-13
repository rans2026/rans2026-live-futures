# Milestones and Path to Production

## M1: Foundation (Completed)
- Modular architecture with interfaces for broker/strategy/notifier/universe
- IBKR paper adapter, Telegram notifier, EMA200 strategy, runtime state store
- Risk model (1% equity), max 20 open positions, 3:00 PM signal cutoff, 3:45 PM forced exit
- Unit tests for strategy and risk sizing

## M2: Reliability Hardening (Next)
- Add retry/circuit-breaker for IBKR and Telegram APIs
- Add idempotent order placement guard (avoid duplicate entries on reconnect)
- Add structured logs (JSON) and per-symbol latency metrics
- Add startup reconciliation (sync state with broker open orders/positions)

## M3: Data/Universe Scale
- Automated S&P500/NASDAQ symbol ingestion job
- Universe batching scheduler with IBKR request-budget limiter
- Dynamic exclusion list (halts, no data, low liquidity)

## M4: Portfolio & Execution Controls
- Daily max loss guardrail
- Max exposure per symbol/sector
- Slippage-aware sizing and min notional checks
- Broker-side order status reconciliation and stale-order cancellation

## M5: Cloud Readiness
- Containerize service
- Move config/secrets to cloud secret manager
- Deploy with health checks, restart policies, and alerting
- Persist state in Redis/Postgres instead of local JSON

## M6: Multi-Strategy Expansion
- Strategy registry (load from config)
- Per-strategy risk budgets
- Shared signal bus and execution queue
- Unified performance analytics (win rate, expectancy, drawdown)

## Acceptance Criteria Before Live Capital
- 2-4 weeks paper trade soak test
- Zero duplicate order incidents
- Daily reconciliation report matched with broker records
- Measured execution slippage within threshold
- Incident playbook for broker/API outage

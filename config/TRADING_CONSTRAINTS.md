# RANS2026 Live Futures Trading Constraints
**Version**: 1.0
**Last Updated**: 2026-04-12
**Status**: FUTURES_LIVE_BUILD

---

## 1. GLOBAL FILTERS
Apply to every futures signal before any order is placed.

```yaml
global_filters:
  fixed_quantity:
    enabled: true
    qty: 2

  no_symbol_overlap:
    enabled: true
    scope: cross_strategy

  max_positions:
    enabled: true
    max_open: 1

  risk_profile:
    rr_target: 2.0
    min_stop_loss_pct: 0.20
    min_entry_price: 20.0
    max_open_positions: 1
    preferred_trailing_supported:
      - ema20
      - atr14_2x
      - none
```

---

## 2. STRATEGY WHITELIST

```yaml
strategy_whitelists:
  camarilla_squeeze_reversal:
    status: ACTIVE
    whitelist:
      - MES
      - MNQ

  classic_pivot_bounce:
    status: ACTIVE
    whitelist:
      - MES

  fair_value_gap:
    status: ACTIVE
    whitelist:
      - MES
      - MNQ

  fvg_retrace:
    status: ACTIVE
    whitelist:
      - MNQ

  gap_fill:
    status: ACTIVE
    whitelist:
      - MES
      - MNQ

  initial_balance_breakout:
    status: ACTIVE
    whitelist:
      - MES

  liquidity_sweep:
    status: ACTIVE
    whitelist:
      - MES
      - MNQ

  pdh_pdl_break_retest:
    status: ACTIVE
    whitelist:
      - MNQ

  pivot_rejection:
    status: ACTIVE
    whitelist:
      - MES
      - MNQ

  vwap_pullback:
    status: ACTIVE
    whitelist:
      - MES
      - MNQ
```

---

## 3. TIME-OF-DAY FILTERS

```yaml
time_filters:
  camarilla_squeeze_reversal:
    hard_start: "09:30"
    hard_stop: "15:30"
    allowed_slots:
      - "09:30-15:30"

  classic_pivot_bounce:
    hard_start: "09:30"
    hard_stop: "15:00"
    allowed_slots:
      - "09:30-15:00"

  fair_value_gap:
    hard_start: "09:40"
    hard_stop: "15:30"
    allowed_slots:
      - "09:40-15:30"

  fvg_retrace:
    hard_start: "09:40"
    hard_stop: "15:30"
    allowed_slots:
      - "09:40-15:30"

  gap_fill:
    hard_start: "09:35"
    hard_stop: "12:00"
    allowed_slots:
      - "09:35-12:00"

  initial_balance_breakout:
    hard_start: "10:30"
    hard_stop: "14:00"
    allowed_slots:
      - "10:30-14:00"

  liquidity_sweep:
    hard_start: "09:45"
    hard_stop: "15:30"
    allowed_slots:
      - "09:45-15:30"

  pdh_pdl_break_retest:
    hard_start: "09:30"
    hard_stop: "15:30"
    allowed_slots:
      - "09:30-15:30"

  pivot_rejection:
    hard_start: "09:30"
    hard_stop: "16:00"
    allowed_slots:
      - "09:30-16:00"

  vwap_pullback:
    hard_start: "09:30"
    hard_stop: "15:00"
    allowed_slots:
      - "09:30-15:00"
```

---

## 3b. DELETED STRATEGIES

```yaml
deleted_strategies:
  - placeholder_none
```

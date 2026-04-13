# Selected Futures Live Strategies

This document describes the selected live futures strategy pack that `rans2026-live-futures` currently trades.

These notes are code-derived from [src/rans/strategies/futures_selected.py](/Users/nagarajuvaraparla/code/personal-repos/rans2026-intra/rans2026-live-futures/src/rans/strategies/futures_selected.py), so the wording here is meant to match the actual implementation rather than an older research intent.

## Shared Execution Rules

- Instruments: `MES` and `MNQ`
- Signal bar sizes: `5m` or `15m`, depending on strategy
- Risk/target model: fixed `1:2` RR by default
- Live order behavior: signal is detected on the bar close; the runner queues the trade and submits the live market entry on the next execution window
- Global quantity: fixed `2` contracts for supported futures symbols

## Strategy Reference

### `camarilla_squeeze_reversal`

- Timeframe: `5m`
- Symbols: `MES`, `MNQ`
- Entry window: `09:30` to `15:30` ET
- Preferred trailing stop: `ema20`
- Setup:
  - Builds prior-day Camarilla `H3/L3/H4/L4` levels
  - Uses `fade` mode if the session opens inside the `L3-H3` band
  - Uses `breakout` mode if the session opens outside that band
- Long trigger:
  - `fade`: current bar probes `L3` and closes with a bullish rejection
  - `breakout`: current bar closes above `H4`
- Short trigger:
  - `fade`: current bar probes `H3` and closes with a bearish rejection
  - `breakout`: current bar closes below `L4`
- Stop logic:
  - long fade stop below `L4`
  - short fade stop above `H4`
  - breakout stop tucked back inside the `H3/L3` structure
- Example:
  - MES opens inside the Camarilla band, flushes into `L3`, then prints a bullish rejection candle; the strategy queues a long with the stop below `L4`

### `classic_pivot_bounce`

- Timeframe: `5m`
- Symbols: `MES`, `MNQ`
- Entry window: `09:30` to `15:00` ET
- Preferred trailing stop: `ema20`
- Setup:
  - Uses previous-day pivot levels `S2/S1/PP/R1/R2`
  - Requires the current candle to tag a pivot level, close back through it, and show above-average volume
  - Bias is filtered by the opening location versus `PP`
- Long trigger:
  - current low touches a pivot level
  - current close finishes back above that level
  - volume is above the recent 10-bar average
  - day open is at or above `PP`
- Short trigger:
  - current high touches a pivot level
  - current close finishes back below that level
  - volume is above the recent 10-bar average
  - day open is at or below `PP`
- Stop logic:
  - fixed structural stop `8` ticks beyond the rejected pivot
- Example:
  - MNQ opens strong above `PP`, pulls back into `R1`, prints a high-volume bounce candle that closes back over `R1`, and queues a long

### `fair_value_gap`

- Timeframe: `5m`
- Symbols: `MES`, `MNQ`
- Entry window: `09:40` to `15:30` ET
- Preferred trailing stop: `ema20`
- Setup:
  - Looks at the last four RTH bars
  - Defines a bullish gap when bar `A` high is below bar `C` low
  - Defines a bearish gap when bar `C` high is below bar `A` low
  - Requires the newest bar to retrace into the gap and then close back out in the original direction
- Long trigger:
  - bullish FVG exists
  - newest bar trades into the gap
  - newest bar closes back above the top of the gap
  - the middle impulse bar is bullish
- Short trigger:
  - bearish FVG exists
  - newest bar trades into the gap
  - newest bar closes back below the bottom of the gap
  - the middle impulse bar is bearish
- Stop logic:
  - stop goes on the far side of the gap
- Example:
  - MES rallies hard, leaves a three-candle imbalance, then one bar dips back into the gap and closes back out above it; the strategy queues a long with stop below the gap floor

### `fvg_retrace`

- Timeframe: `5m`
- Symbols: `MNQ` in live constraints today
- Entry window: `09:40` to `15:30` ET
- Preferred trailing stop: `ema20`
- Setup:
  - Uses the exact same evaluator as `fair_value_gap`
  - Kept as a separate strategy id for independent enable/disable and reporting
- Stop logic:
  - identical to `fair_value_gap`
- Example:
  - MNQ prints the same retrace-and-close-back-out pattern as the base FVG logic, but it is tracked under the `fvg_retrace` strategy label

### `gap_fill`

- Timeframe: `5m`
- Symbols: `MES`, `MNQ`
- Entry window: `09:35` to `12:00` ET
- Preferred trailing stop: `none`
- Setup:
  - Compares the current RTH session open to the prior session close
  - Requires a meaningful overnight gap of at least `8` points
  - Looks for price rotation back toward the prior close after the open
- Short trigger:
  - positive gap up at the open
  - current close falls below the session open
  - current close remains above prior close
- Long trigger:
  - negative gap down at the open
  - current close rises above the session open
  - current close remains below prior close
- Stop logic:
  - stop goes beyond the current bar extreme and the session-open reference by `2` ticks
- Example:
  - MNQ gaps up well above yesterday’s close, fails to hold the opening level, and rolls back under the session open while still above prior close; the strategy queues a short looking for a gap-fill continuation

### `initial_balance_breakout`

- Timeframe: `15m`
- Symbols: `MES`, `MNQ`
- Entry window: `10:30` to `14:00` ET
- Preferred trailing stop: `atr14_2x`
- Setup:
  - Builds the initial balance from `09:30` to `10:30` ET
  - Rejects sessions where the IB range is too small or too large
  - Requires the breakout candle to close beyond the IB edge on strong relative volume
- Long trigger:
  - close above IB high
  - volume above `1.5x` the average volume of the IB bars
- Short trigger:
  - close below IB low
  - volume above `1.5x` the average volume of the IB bars
- Stop logic:
  - stop is placed `8` ticks back inside the IB
- Example:
  - After the first hour compresses, MES breaks above the IB high on a large 15-minute expansion candle with strong volume; the strategy queues a long

### `liquidity_sweep`

- Timeframe: `5m`
- Symbols: `MES`, `MNQ`
- Entry window: `09:45` to `15:30` ET
- Preferred trailing stop: `atr14_2x`
- Setup:
  - Finds confirmed short-term swing highs and lows
  - Looks for a stop-run beyond the latest swing, followed by a close back inside the level
  - Requires a rejection-style candle
- Short trigger:
  - current high sweeps above the latest confirmed swing high
  - current close finishes back below that swing high
  - candle qualifies as a bearish rejection
- Long trigger:
  - current low sweeps below the latest confirmed swing low
  - current close finishes back above that swing low
  - candle qualifies as a bullish rejection
- Stop logic:
  - stop goes `2` ticks beyond the sweep extreme
- Example:
  - MNQ pokes above the most recent intraday swing high, stalls, and closes back below it with an upper-wick rejection; the strategy queues a short

### `pdh_pdl_break_retest`

- Timeframe: `5m`
- Symbols: `MES`, `MNQ`
- Entry window: `09:30` to `15:30` ET
- Preferred trailing stop: `ema20`
- Setup:
  - Uses prior-day high (`PDH`) and prior-day low (`PDL`)
  - Requires an initial break through the level and then a quick retest/hold sequence
  - Uses a tolerance based on ATR
- Long trigger:
  - an earlier recent bar closes above `PDH`
  - one of the following bars retests near `PDH`
  - current close is back above `PDH`
- Short trigger:
  - an earlier recent bar closes below `PDL`
  - one of the following bars retests near `PDL`
  - current close is back below `PDL`
- Stop logic:
  - stop sits beyond the retest swing, padded by ATR/tolerance
- Example:
  - MES breaks yesterday’s high in the first hour, then pulls back to test it from above and closes strong again; the strategy queues a long on the retest continuation

### `pivot_rejection`

- Timeframe: `5m`
- Symbols: `MES`, `MNQ`
- Entry window: `09:30` to `16:00` ET
- Preferred trailing stop: `ema20`
- Setup:
  - Simple rejection model around `S1` and `R1`
  - No explicit volume filter in the current implementation
- Long trigger:
  - current low trades to or below `S1`
  - current close finishes back above `S1`
- Short trigger:
  - current high trades to or above `R1`
  - current close finishes back below `R1`
- Stop logic:
  - fixed `12` point stop beyond the rejected pivot edge
- Example:
  - MNQ tags `R1`, cannot hold above it, and closes back underneath; the strategy queues a short with a stop above the rejection

### `vwap_pullback`

- Timeframe: `5m`
- Symbols: `MES`, `MNQ`
- Entry window: `09:30` to `15:00` ET
- Preferred trailing stop: `ema20`
- Setup:
  - Requires trend alignment using session VWAP plus `EMA20/EMA50`
  - Uses previous-day pivot references for pullback location
  - Requires a rejection candle in the pullback zone
- Long trigger:
  - trend state is bullish
  - current low pulls into the area between `PP` and `R1`
  - current close reclaims `PP`
  - candle is a bullish rejection
- Short trigger:
  - trend state is bearish
  - current high pulls into the area between `S1` and `PP`
  - current close loses `PP`
  - candle is a bearish rejection
- Stop logic:
  - stop sits beyond the pullback extreme with at least `1.2 x ATR`
- Example:
  - MES trends above VWAP all morning, dips into the `PP-R1` zone, prints a lower-wick rejection, and closes back above `PP`; the strategy queues a long continuation

## Notes

- `fvg_retrace` and `fair_value_gap` currently share the same signal evaluator; they are separate strategy ids for controls and reporting, not separate pattern logic
- Live constraints in [config/TRADING_CONSTRAINTS.md](/Users/nagarajuvaraparla/code/personal-repos/rans2026-intra/rans2026-live-futures/config/TRADING_CONSTRAINTS.md) decide which of these strategies and symbols are currently enabled

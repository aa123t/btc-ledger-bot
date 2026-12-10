# Strategy — Patient Relative-Strength Momentum with Drawdown Control

## Objective Function
`btc-ledger/v1` ranks entries by:

$$\text{Score} = \left\lfloor F \times (1 - D) \right\rfloor$$

where $F$ is Final BTC (in `pBTC`) after 288 fifteen-minute candles (72 hours) with a **0.3% fee per side** (0.6% round-trip), and $D$ is worst portfolio drawdown. Because every round trip costs 60 bps and drawdown directly multiplies and penalizes final BTC, high-frequency trading is strictly dominated by selective, trend-following entries with tight downside control.

## Core Design

1. **Exact Integer Accounting Mirror**
   - Tracks `btc`, per-asset `positions`, next-open fills, 0.3% fee deductions (`* 9970 // 10000`), and portfolio `peak_equity` in exact integer `pBTC` matching the house engine.

2. **Selective Multi-Factor Entry (Single Concentrated Position)**
   - **Warmup & Cooldown**: Waits 10 bars to stabilize EMAs and enforces a 6-bar cooldown after closing an asset to prevent fee churn.
   - **Trend Alignment**: Requires fast EMA (6) above slow EMA (18) by at least +35 bps.
   - **Momentum & Breakout**: Requires positive 3-bar return ($\ge +45$ bps) and a close breaking above the prior 8-bar highest close by at least +25 bps.
   - **Candle & Volatility Hygiene**: Requires a bullish candle (`close > open`) without an upper rejection wick exceeding 55% of the bar range, and skips assets with extreme average intrabar volatility (> 450 bps).
   - **Cross-Asset Relative Strength**: Selects the leading asset among ETH, SOL, and RAY (skipping an asset if another tracked asset has substantially stronger 3-bar momentum).
   - **Single-Position Concentration**: Holds at most one alt/BTC position at a time (35% base size, 50% on high conviction) so correlated altcoin pullbacks against BTC do not compound portfolio drawdown.

3. **Drawdown-First Exit Rules**
   - **Hard Stop-Loss**: Immediate 100% exit if price falls $\ge 1.40\%$ below entry.
   - **Adaptive Trailing Stop**: 1.20% trailing stop from peak close since entry; tightens to 0.75% once unrealized gain reaches +2.20% to lock in profits.
   - **Trend Breakdown**: Exits after a 3-bar minimum hold if fast EMA crosses below slow EMA by 15 bps.
   - **Portfolio Circuit Breaker**: Halts new entries if cumulative portfolio drawdown reaches 2.20%.
   - **Clean End-of-Window Close**: Exits open positions by step 282 so no stray order is left unfilled on step 288.

4. **Minimum-Bar Guarantee**
   - To satisfy the rule requiring at least one filled trade of the bot's own, if no high-conviction setup occurs by step 256 (out of 288), the bot executes a controlled 20% probe trade (preferring ETH/BTC) and exits cleanly after 2 bars or on profit.

## Determinism & Constraints
- Zero external libraries (Python 3 standard library only), zero network calls, zero randomness.
- Lockstep stdin/stdout JSONL with immediate flush on every line; identical byte-for-byte output across repeated runs.

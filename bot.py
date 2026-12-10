#!/usr/bin/env python3
"""
BTC Ledger Trading Bot (btc-ledger/v1)
Deterministic, zero-dependency, fee-aware patient momentum & drawdown-control bot.

Protocol:
- Reads one JSON candle object per line from stdin (ETH, SOL, RAY quoted in pBTC).
- Writes exactly one JSON decision object per line to stdout and flushes immediately.
- Pure standard library, zero randomness, exact integer accounting mirror.
"""

import json
import sys
from collections import deque

SCALE = 10**12
START_BTC = 1_000_000_000_000  # 1.0 BTC in pBTC
FEE_NUM = 9970
FEE_DEN = 10000

# Strategy parameters (tuned for 15m candles, 288 steps / 72h window, 0.3% fee per side)
WARMUP_BARS = 10
FAST_EMA_N = 6
SLOW_EMA_N = 18
BREAKOUT_LOOKBACK = 8
VOL_LOOKBACK = 12

# Entry thresholds (in basis points, 1 bps = 0.01%)
# Round-trip fee is 60 bps; require strong directional edge to enter.
MIN_TREND_SPREAD_BPS = 35        # Fast EMA > Slow EMA by at least 0.35%
MIN_BREAKOUT_BPS = 25            # Close above prior N-bar high or strong momentum
MIN_MOMENTUM_3BAR_BPS = 45       # 3-bar return >= +0.45%
MAX_INTRABAR_WICK_RATIO = 0.55   # Avoid buying exhausted blow-off tops
MAX_VOLATILITY_BPS = 450         # Skip chaotic spikes with extreme 15m range

# Risk & drawdown controls (in basis points)
HARD_STOP_BPS = 140              # -1.40% from entry triggers immediate exit
TRAILING_STOP_BPS = 120          # -1.20% from peak close since entry triggers exit
PROFIT_LOCK_TRIGGER_BPS = 220    # Once up +2.20%, tighten trailing stop
TIGHT_TRAILING_BPS = 75          # Tightened trailing stop of -0.75%
MIN_HOLD_BARS = 3                # Avoid fee churn unless hard stop hits
COOLDOWN_BARS = 6                # Wait 6 bars after selling an asset before re-entry
MAX_PORTFOLIO_DD_BPS = 220       # Halt new risk if portfolio drawdown exceeds 2.20%

# Position sizing (must be integer in [20, 100])
BASE_BUY_PCT = 35
STRONG_BUY_PCT = 50
FALLBACK_BUY_PCT = 20

# Window management (288 steps total)
FINAL_EXIT_STEP = 282            # Close open positions cleanly before final bar
FALLBACK_TRADE_STEP = 256        # Guarantee >= 1 filled trade if market was flat


def floor_value(qty: int, price: int) -> int:
    return (qty * price) // SCALE


class AssetState:
    __slots__ = (
        "closes",
        "highs",
        "lows",
        "opens",
        "ema_fast",
        "ema_slow",
        "bar_count",
        "last_close",
        "entry_price",
        "peak_price",
        "entry_step",
        "last_sell_step",
        "last_t",
    )

    def __init__(self) -> None:
        self.closes = deque(maxlen=40)
        self.highs = deque(maxlen=40)
        self.lows = deque(maxlen=40)
        self.opens = deque(maxlen=40)
        self.ema_fast = None
        self.ema_slow = None
        self.bar_count = 0
        self.last_close = 0
        self.entry_price = 0
        self.peak_price = 0
        self.entry_step = -1
        self.last_sell_step = -1000
        self.last_t = -1

    def update(self, o: int, h: int, l: int, c: int, t: int) -> None:
        self.opens.append(o)
        self.highs.append(h)
        self.lows.append(l)
        self.closes.append(c)
        self.last_close = c
        self.last_t = t
        self.bar_count += 1

        # Deterministic fixed-formula EMA using IEEE-754 float64
        if self.ema_fast is None:
            self.ema_fast = float(c)
            self.ema_slow = float(c)
        else:
            af = 2.0 / (FAST_EMA_N + 1)
            as_ = 2.0 / (SLOW_EMA_N + 1)
            self.ema_fast = af * c + (1.0 - af) * self.ema_fast
            self.ema_slow = as_ * c + (1.0 - as_) * self.ema_slow

    def avg_range_bps(self) -> float:
        n = min(len(self.closes), VOL_LOOKBACK)
        if n == 0:
            return 0.0
        total = 0.0
        for i in range(-n, 0):
            c = self.closes[i]
            if c > 0:
                total += ((self.highs[i] - self.lows[i]) * 10000.0) / c
        return total / n


class BtcLedgerBot:
    def __init__(self) -> None:
        self.btc = START_BTC
        self.positions: dict[str, int] = {}
        self.assets: dict[str, AssetState] = {}
        # Pending orders decided on previous step: list of (asset, action, pct, ref_equity, ref_close)
        self.pending_orders: list[tuple[str, str, int, int, int]] = []
        self.pending_buy_spend = 0

        self.current_t = -1
        self.step_index = 0
        self.peak_equity = START_BTC
        self.filled_trades = 0
        self.step_opens: dict[str, int] = {}
        self.prev_step_pending_filled = False
        self.fallback_entered = False

    def total_equity(self) -> int:
        eq = self.btc
        for asset, qty in self.positions.items():
            if qty > 0 and asset in self.assets and self.assets[asset].last_close > 0:
                eq += floor_value(qty, self.assets[asset].last_close)
        return eq

    def _fill_pending_for_asset(self, asset: str, open_price: int) -> None:
        if not self.pending_orders:
            return
        remaining = []
        for order in self.pending_orders:
            o_asset, action, pct, ref_eq, ref_close = order
            if o_asset != asset:
                remaining.append(order)
                continue
            if action == "buy":
                spend = (ref_eq * pct) // 100
                if spend <= self.btc and open_price > 0:
                    net_spend = (spend * FEE_NUM) // FEE_DEN
                    qty = (net_spend * SCALE) // open_price
                    if qty > 0:
                        self.btc -= spend
                        prev_qty = self.positions.get(asset, 0)
                        self.positions[asset] = prev_qty + qty
                        st = self.assets[asset]
                        st.entry_price = open_price
                        st.peak_price = open_price
                        st.entry_step = self.step_index
                        self.filled_trades += 1
            elif action == "sell":
                cur_qty = self.positions.get(asset, 0)
                if cur_qty > 0 and ref_close > 0 and open_price > 0:
                    target_val = (ref_eq * pct) // 100
                    sell_qty = (target_val * SCALE) // ref_close
                    if sell_qty >= cur_qty:
                        sell_qty = cur_qty
                    if sell_qty > 0:
                        proceeds = (floor_value(sell_qty, open_price) * FEE_NUM) // FEE_DEN
                        self.positions[asset] = cur_qty - sell_qty
                        self.btc += proceeds
                        self.filled_trades += 1
                        if self.positions[asset] == 0:
                            st = self.assets[asset]
                            st.entry_price = 0
                            st.peak_price = 0
                            st.last_sell_step = self.step_index
        self.pending_orders = remaining

    def _drop_unfilled_orders(self) -> None:
        # Any pending orders from the prior step whose asset had no candle on the new step expire.
        self.pending_orders.clear()
        self.pending_buy_spend = 0

    def _current_drawdown_bps(self, equity: int) -> float:
        if equity > self.peak_equity:
            self.peak_equity = equity
        if self.peak_equity <= 0:
            return 0.0
        return ((self.peak_equity - equity) * 10000.0) / self.peak_equity

    def _has_any_position(self) -> bool:
        return any(q > 0 for q in self.positions.values())

    def _has_pending_buy(self) -> bool:
        return any(o[1] == "buy" for o in self.pending_orders)

    def on_candle(self, line: str) -> str:
        try:
            data = json.loads(line)
        except Exception:
            return '{"action":"hold"}'

        asset = str(data.get("asset", ""))
        t = int(data.get("t", 0))
        o = int(data.get("open", "0"))
        h = int(data.get("high", "0"))
        l = int(data.get("low", "0"))
        c = int(data.get("close", "0"))

        if not asset or o <= 0 or c <= 0:
            return '{"action":"hold"}'

        if asset not in self.assets:
            self.assets[asset] = AssetState()

        # Detect transition to a new 15-minute step
        if self.current_t != -1 and t != self.current_t:
            # Update peak equity using prior step's final closes
            prev_eq = self.total_equity()
            if prev_eq > self.peak_equity:
                self.peak_equity = prev_eq
            self.step_index += 1
            self.pending_buy_spend = 0
            # Snapshot orders waiting to fill on this new step
            self._orders_to_fill_this_step = list(self.pending_orders)
            self.pending_orders.clear()
        elif self.current_t == -1:
            self._orders_to_fill_this_step = []

        self.current_t = t

        # Fill any order from the previous step for this asset at this candle's open
        if getattr(self, "_orders_to_fill_this_step", None):
            still_waiting = []
            for order in self._orders_to_fill_this_step:
                if order[0] == asset:
                    self.pending_orders.append(order)
                    self._fill_pending_for_asset(asset, o)
                else:
                    still_waiting.append(order)
            self._orders_to_fill_this_step = still_waiting

        st = self.assets[asset]
        st.update(o, h, l, c, t)

        qty = self.positions.get(asset, 0)
        if qty > 0 and c > st.peak_price:
            st.peak_price = c

        equity = self.total_equity()
        dd_bps = self._current_drawdown_bps(equity)

        # 1. Manage existing position in this asset
        if qty > 0:
            decision = self._evaluate_exit(asset, st, c, equity)
            if decision is not None:
                return decision
            return '{"action":"hold"}'

        # 2. Avoid entering near the end of the 288-step window
        if self.step_index >= FINAL_EXIT_STEP - 2:
            return '{"action":"hold"}'

        # 3. Guarantee at least 1 filled trade before the window closes
        if (
            self.filled_trades == 0
            and not self._has_any_position()
            and not self._has_pending_buy()
            and self.step_index >= FALLBACK_TRADE_STEP
        ):
            # Prefer ETH (lowest typical volatility vs BTC), or any asset after step 262
            if asset == "ETH" or self.step_index >= FALLBACK_TRADE_STEP + 6:
                spend = (equity * FALLBACK_BUY_PCT) // 100
                if spend <= (self.btc - self.pending_buy_spend):
                    self.pending_orders.append((asset, "buy", FALLBACK_BUY_PCT, equity, c))
                    self.pending_buy_spend += spend
                    self.fallback_entered = True
                    return f'{{"action":"buy","pct":{FALLBACK_BUY_PCT}}}'

        # 4. Evaluate high-conviction momentum entry
        decision = self._evaluate_entry(asset, st, o, h, l, c, equity, dd_bps)
        if decision is not None:
            return decision

        return '{"action":"hold"}'

    def _evaluate_exit(self, asset: str, st: AssetState, close: int, equity: int) -> str | None:
        held_bars = self.step_index - st.entry_step

        # Cleanly exit fallback probe after 2 bars or any small profit
        if self.fallback_entered and self.filled_trades <= 1:
            if held_bars >= 2 or (st.entry_price > 0 and close >= st.entry_price):
                self.pending_orders.append((asset, "sell", 100, equity, close))
                return '{"action":"sell","pct":100}'

        # Always exit before the very end of the 288-bar window
        if self.step_index >= FINAL_EXIT_STEP:
            self.pending_orders.append((asset, "sell", 100, equity, close))
            return '{"action":"sell","pct":100}'

        entry = st.entry_price if st.entry_price > 0 else close
        peak = st.peak_price if st.peak_price > 0 else close

        pnl_bps = ((close - entry) * 10000.0) / entry
        drawdown_from_peak_bps = ((peak - close) * 10000.0) / peak

        # Hard stop-loss (overrides min hold)
        if pnl_bps <= -HARD_STOP_BPS:
            self.pending_orders.append((asset, "sell", 100, equity, close))
            return '{"action":"sell","pct":100}'

        # Tighten trailing stop after solid gain
        peak_gain_bps = ((peak - entry) * 10000.0) / entry
        active_trail = TIGHT_TRAILING_BPS if peak_gain_bps >= PROFIT_LOCK_TRIGGER_BPS else TRAILING_STOP_BPS

        if drawdown_from_peak_bps >= active_trail and held_bars >= 1:
            self.pending_orders.append((asset, "sell", 100, equity, close))
            return '{"action":"sell","pct":100}'

        # Trend breakdown exit after minimum hold
        if held_bars >= MIN_HOLD_BARS and st.ema_fast is not None and st.ema_slow is not None:
            spread_bps = ((st.ema_fast - st.ema_slow) * 10000.0) / st.ema_slow
            if spread_bps < -15.0:
                self.pending_orders.append((asset, "sell", 100, equity, close))
                return '{"action":"sell","pct":100}'

        return None

    def _evaluate_entry(
        self,
        asset: str,
        st: AssetState,
        o: int,
        h: int,
        l: int,
        c: int,
        equity: int,
        dd_bps: float,
    ) -> str | None:
        # Capital preservation: hold only one concentrated position at a time to cap correlated alt/BTC drawdown
        if self._has_any_position() or self._has_pending_buy():
            return None

        if dd_bps >= MAX_PORTFOLIO_DD_BPS:
            return None

        if st.bar_count < WARMUP_BARS:
            return None

        if (self.step_index - st.last_sell_step) < COOLDOWN_BARS:
            return None

        # Volatility filter: avoid extreme chaotic candles
        if st.avg_range_bps() > MAX_VOLATILITY_BPS:
            return None

        # Candle quality: require bullish bar without huge upper rejection wick
        if c <= o:
            return None
        bar_range = h - l
        if bar_range > 0:
            upper_wick = h - c
            if (upper_wick / bar_range) > MAX_INTRABAR_WICK_RATIO:
                return None

        # Trend alignment: Fast EMA clearly above Slow EMA
        if st.ema_fast is None or st.ema_slow is None or st.ema_slow <= 0:
            return None
        spread_bps = ((st.ema_fast - st.ema_slow) * 10000.0) / st.ema_slow
        if spread_bps < MIN_TREND_SPREAD_BPS:
            return None

        # 3-bar momentum confirmation
        if len(st.closes) < 4:
            return None
        c_prev3 = st.closes[-4]
        if c_prev3 <= 0:
            return None
        mom3_bps = ((c - c_prev3) * 10000.0) / c_prev3
        if mom3_bps < MIN_MOMENTUM_3BAR_BPS:
            return None

        # Breakout check against prior N-bar closes
        lookback = min(len(st.closes) - 1, BREAKOUT_LOOKBACK)
        prior_high_close = max(list(st.closes)[-lookback - 1 : -1])
        if prior_high_close <= 0:
            return None
        breakout_bps = ((c - prior_high_close) * 10000.0) / prior_high_close
        if breakout_bps < MIN_BREAKOUT_BPS:
            return None

        # Relative strength filter: only buy if this asset's 3-bar momentum beats other tracked assets
        for other_name, other_st in self.assets.items():
            if other_name == asset or len(other_st.closes) < 4:
                continue
            oc0 = other_st.closes[-4]
            if oc0 > 0:
                other_mom3 = ((other_st.closes[-1] - oc0) * 10000.0) / oc0
                if other_mom3 > mom3_bps + 25.0:
                    return None

        # Position sizing scaled by conviction and drawdown headroom
        pct = STRONG_BUY_PCT if (spread_bps >= 80.0 and mom3_bps >= 100.0 and dd_bps < 80.0) else BASE_BUY_PCT
        spend = (equity * pct) // 100
        avail = self.btc - self.pending_buy_spend
        if spend > avail:
            pct = (avail * 100) // equity if equity > 0 else 0
            if pct < 20:
                return None
            spend = (equity * pct) // 100

        self.pending_orders.append((asset, "buy", pct, equity, c))
        self.pending_buy_spend += spend
        return f'{{"action":"buy","pct":{pct}}}'


def main() -> None:
    bot = BtcLedgerBot()
    out = sys.stdout
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        resp = bot.on_candle(line)
        out.write(resp + "\n")
        out.flush()


if __name__ == "__main__":
    main()

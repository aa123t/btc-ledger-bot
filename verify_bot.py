#!/usr/bin/env python3
"""
Exact btc-ledger/v1 local rules simulator and dual-run determinism verifier.
Implements the official integer pBTC math, 0.3% fee, next-open fills,
worst drawdown, and floor(F * e_w / peak_w) score.
"""

import json
import math
import os
import subprocess
import sys

SCALE = 10**12
START_BTC = 1_000_000_000_000
FEE_NUM = 9970
FEE_DEN = 10000


def floor_value(q: int, p: int) -> int:
    return (q * p) // SCALE


def generate_regime_candles(regime: str, steps: int = 288) -> list[list[dict]]:
    """Generate deterministic 15m candles for ETH, SOL, RAY in pBTC."""
    base_prices = {
        "ETH": 35_000_000_000,   # 0.035 BTC
        "SOL": 2_000_000_000,    # 0.002 BTC
        "RAY": 45_000_000,       # 0.000045 BTC
    }
    prices = dict(base_prices)
    t0 = 1765455300000
    all_steps = []

    for s in range(steps):
        step_lines = []
        t = t0 + s * 900_000
        for asset in ("ETH", "SOL", "RAY"):
            o = prices[asset]
            if regime == "sol_uptrend":
                if asset == "SOL":
                    drift = 0.0038 if 30 <= s <= 150 else (-0.0012 if 150 < s <= 210 else 0.0003)
                elif asset == "ETH":
                    drift = 0.0006 * math.sin(s / 10.0)
                else:
                    drift = -0.0004 * math.cos(s / 8.0)
            elif regime == "crash_downtrend":
                drift = -0.0025 if 20 <= s <= 160 else 0.0004 * math.sin(s / 7.0)
            elif regime == "flat_chop":
                drift = 0.0008 * math.sin(s * 0.9 + (0 if asset == "ETH" else 1.5))
            else:  # multi_wave
                phase = 0.0 if asset == "ETH" else (2.1 if asset == "SOL" else 4.2)
                drift = 0.0045 * math.sin((s / 28.0) + phase)

            c = max(1000, int(o * (1.0 + drift)))
            wick = max(1, int(max(o, c) * 0.0025))
            h = max(o, c) + wick
            l = max(1, min(o, c) - wick)
            prices[asset] = c
            step_lines.append({
                "asset": asset,
                "t": t,
                "open": str(o),
                "high": str(h),
                "low": str(l),
                "close": str(c),
                "volume": "0",
            })
        all_steps.append(step_lines)
    return all_steps


def run_bot(bot_cmd: list[str], steps_data: list[list[dict]]) -> list[str]:
    proc = subprocess.Popen(
        bot_cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    outputs = []
    assert proc.stdin is not None and proc.stdout is not None
    for step_lines in steps_data:
        for candle in step_lines:
            proc.stdin.write(json.dumps(candle) + "\n")
            proc.stdin.flush()
            out_line = proc.stdout.readline()
            if not out_line:
                raise RuntimeError("Bot exited prematurely")
            outputs.append(out_line.strip())
    proc.stdin.close()
    err = proc.stderr.read() if proc.stderr else ""
    rc = proc.wait(timeout=5)
    if rc != 0:
        raise RuntimeError(f"Bot exited with code {rc}: {err}")
    return outputs


def score_run(steps_data: list[list[dict]], outputs: list[str]) -> dict:
    btc = START_BTC
    pos = {"ETH": 0, "SOL": 0, "RAY": 0}
    latest_close = {}
    pending = []  # (asset, action, pct, E, latest_close_at_decision)
    equity_curve = [START_BTC]
    filled_trades = 0
    idx = 0

    for step_i, step_lines in enumerate(steps_data):
        opens = {c["asset"]: int(c["open"]) for c in step_lines}
        # Fill pending orders from previous step in order decided
        for asset, action, pct, ref_e, ref_c in pending:
            if asset not in opens:
                continue
            op = opens[asset]
            if action == "buy":
                spend = (ref_e * pct) // 100
                if spend <= btc:
                    qty = (((spend * FEE_NUM) // FEE_DEN) * SCALE) // op
                    if qty > 0:
                        btc -= spend
                        pos[asset] += qty
                        filled_trades += 1
            elif action == "sell":
                cur_qty = pos[asset]
                if cur_qty > 0 and ref_c > 0:
                    sell_qty = (((ref_e * pct) // 100) * SCALE) // ref_c
                    if sell_qty >= cur_qty:
                        sell_qty = cur_qty
                    if sell_qty > 0:
                        proceeds = (floor_value(sell_qty, op) * FEE_NUM) // FEE_DEN
                        pos[asset] -= sell_qty
                        btc += proceeds
                        filled_trades += 1
        pending = []
        pending_buy_spend = 0

        for candle in step_lines:
            asset = candle["asset"]
            close_p = int(candle["close"])
            latest_close[asset] = close_p
            raw = outputs[idx]
            idx += 1

            # Compute total holdings E as of this line
            e_now = btc + sum(
                floor_value(pos[a], latest_close[a])
                for a in pos
                if pos[a] > 0 and a in latest_close
            )

            try:
                dec = json.loads(raw)
            except Exception:
                dec = {}

            if isinstance(dec, dict):
                act = dec.get("action")
                if act in ("buy", "sell") and set(dec.keys()) == {"action", "pct"}:
                    pct_val = dec.get("pct")
                    if isinstance(pct_val, (int, float)) and not isinstance(pct_val, bool):
                        if float(pct_val).is_integer() and 20 <= int(pct_val) <= 100:
                            n = int(pct_val)
                            if act == "buy":
                                spend = (e_now * n) // 100
                                if spend <= btc - pending_buy_spend:
                                    pending_buy_spend += spend
                                    pending.append((asset, "buy", n, e_now, close_p))
                            else:
                                pending.append((asset, "sell", n, e_now, close_p))

        # End of step equity
        e_step = btc + sum(
            floor_value(pos[a], latest_close[a])
            for a in pos
            if pos[a] > 0 and a in latest_close
        )
        equity_curve.append(e_step)

    # Final liquidation at latest close with 0.3% fee
    final_btc = btc
    for a, q in pos.items():
        if q > 0 and a in latest_close:
            final_btc += (floor_value(q, latest_close[a]) * FEE_NUM) // FEE_DEN
    equity_curve.append(final_btc)

    # Exact integer worst drawdown ratio e_w / peak_w
    peak = equity_curve[0]
    w_e, w_peak = equity_curve[0], peak
    for e in equity_curve[1:]:
        if e > peak:
            peak = e
        # Compare e / peak < w_e / w_peak via cross-multiplication
        if e * w_peak < w_e * peak:
            w_e, w_peak = e, peak

    score = (final_btc * w_e) // w_peak
    dd_pct = ((w_peak - w_e) * 100.0) / w_peak
    return {
        "final_btc": final_btc / SCALE,
        "worst_dd_pct": dd_pct,
        "score_pbtc": score,
        "filled_trades": filled_trades,
    }


def main() -> None:
    here = os.path.dirname(os.path.abspath(__file__))
    bot_cmd = [sys.executable, os.path.join(here, "bot.py")]

    for regime in ("sol_uptrend", "multi_wave", "crash_downtrend", "flat_chop"):
        steps_data = generate_regime_candles(regime)
        run1 = run_bot(bot_cmd, steps_data)
        run2 = run_bot(bot_cmd, steps_data)
        assert run1 == run2, f"Determinism check FAILED on {regime}!"
        res = score_run(steps_data, run1)
        assert res["filled_trades"] >= 1, f"Minimum 1 trade check FAILED on {regime}!"
        print(
            f"[{regime:15s}] DETERMINISTIC=OK | trades={res['filled_trades']:2d} | "
            f"final_btc={res['final_btc']:.6f} | worst_dd={res['worst_dd_pct']:.3f}% | "
            f"score={res['score_pbtc']:,} pBTC"
        )


if __name__ == "__main__":
    main()

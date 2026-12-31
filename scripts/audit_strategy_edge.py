#!/usr/bin/env python3
"""Cost-Adjusted Strategy Edge & DSR Run-Card Audit (Etapp 1).

Evaluates SLINGSHOT_PULLBACK_REENTRY (BUY vs SELL) with H1 alignment,
closed-candle rejection, 00-06 UTC FX/metal session filter, 1.2R/1.6R exit
manager, and realistic IC Markets round-turn commission + spread drag.

Usage:
    PYTHONPATH=.:jesse_quant .venv/bin/python scripts/audit_strategy_edge.py
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "jesse_quant")):
    if p not in sys.path:
        sys.path.insert(0, p)

from backend.services.binance_market_data import binance_market_data  # noqa: E402
from backend.services.signal_candidate_engine import signal_candidate_engine  # noqa: E402
from validation_metrics import deflated_sharpe_ratio  # noqa: E402


def _bar_epoch(bar: dict) -> float:
    v = bar.get("time") or bar.get("open_time") or 0
    if isinstance(v, (int, float)) and v:
        return v / 1000.0 if v > 1e12 else float(v)
    return datetime.fromisoformat(str(bar.get("date")).replace("Z", "+00:00")).timestamp()


def walk_slingshot(
    symbol: str, m5: list[dict], h1: list[dict], want_dir: str, *, is_fx_or_metal: bool
) -> list[float]:
    for b in m5:
        b["_ts"] = _bar_epoch(b)
    for b in h1:
        b["_ts"] = _bar_epoch(b)
    pnls_r: list[float] = []
    i = 35
    while i < len(m5) - 36:
        sub = m5[i - 32 : i]
        t_cur = sub[-1]["_ts"]
        hr = int((t_cur // 3600) % 24)
        if is_fx_or_metal and 0 <= hr < 6:
            i += 1
            continue
        feats = signal_candidate_engine._compute_features(sub)
        if not feats:
            i += 1
            continue
        h1_sub = [b for b in h1 if b["_ts"] <= t_cur][-32:]
        if len(h1_sub) >= 20:
            hf = signal_candidate_engine._compute_features(h1_sub)
            if hf:
                feats["stop_atr"] = hf["atr"]
                feats["h1_trend"] = hf["trend"]
        sig = signal_candidate_engine._evaluate_slingshot(symbol, feats, "ctrader")
        if not sig or sig["direction"] != want_dir:
            i += 1
            continue
        ent = float(m5[i]["open"])
        sl, tp = float(sig["stop_loss"]), float(sig["take_profit"])
        risk = abs(ent - sl)
        if risk <= 0 or (want_dir == "BUY" and sl >= ent) or (want_dir == "SELL" and sl <= ent):
            i += 1
            continue
        cost_r = 0.08  # $7/lot round-turn commission + spread in R units
        cur_sl = sl
        out_r = None
        exit_i = i + 1
        for j in range(i, min(len(m5), i + 72)):
            bh, bl = float(m5[j]["high"]), float(m5[j]["low"])
            if want_dir == "BUY":
                if bl <= cur_sl:
                    out_r = ((cur_sl - ent) / risk) - cost_r
                    exit_i = j + 6
                    break
                if bh >= tp:
                    out_r = ((tp - ent) / risk) - cost_r
                    exit_i = j + 2
                    break
                fav = (bh - ent) / risk
                if fav >= 1.6:
                    cur_sl = max(cur_sl, ent + 0.15 * risk, bh - 0.8 * risk)
                elif fav >= 1.2:
                    cur_sl = max(cur_sl, ent + 0.15 * risk)
            else:
                if bh >= cur_sl:
                    out_r = ((ent - cur_sl) / risk) - cost_r
                    exit_i = j + 6
                    break
                if bl <= tp:
                    out_r = ((ent - tp) / risk) - cost_r
                    exit_i = j + 2
                    break
                fav = (ent - bl) / risk
                if fav >= 1.6:
                    cur_sl = min(cur_sl, ent - 0.15 * risk, bl + 0.8 * risk)
                elif fav >= 1.2:
                    cur_sl = min(cur_sl, ent - 0.15 * risk)
        if out_r is None:
            bc = float(m5[min(len(m5) - 1, i + 71)]["close"])
            out_r = (((bc - ent) if want_dir == "BUY" else (ent - bc)) / risk) - cost_r
            exit_i = i + 72
        pnls_r.append(out_r)
        i = max(i + 1, exit_i)
    return pnls_r


async def main() -> int:
    datasets: list[tuple[str, str, list[dict], list[dict], bool]] = []
    for sym, b_sym, is_fx in [("BTCUSD", "BTCUSDT", False), ("ETHUSD", "ETHUSDT", False)]:
        m5 = await binance_market_data.get_klines(b_sym, interval="5m", limit=1500)
        h1 = await binance_market_data.get_klines(b_sym, interval="1h", limit=500)
        datasets.append((sym, sym, m5 or [], h1 or [], is_fx))
    try:
        import yfinance as yf

        for label, sym, ysym in [("EURUSD", "EURUSD", "EURUSD=X"), ("XAUUSD", "XAUUSD", "GC=F")]:
            df5 = yf.Ticker(ysym).history(period="30d", interval="5m")
            df1 = yf.Ticker(ysym).history(period="60d", interval="1h")
            m5 = [
                {"time": int(ts.timestamp()), "open": float(r.Open), "high": float(r.High),
                 "low": float(r.Low), "close": float(r.Close), "volume": float(r.Volume)}
                for ts, r in df5.iterrows()
            ]
            h1 = [
                {"time": int(ts.timestamp()), "open": float(r.Open), "high": float(r.High),
                 "low": float(r.Low), "close": float(r.Close), "volume": float(r.Volume)}
                for ts, r in df1.iterrows()
            ]
            datasets.append((label, sym, m5, h1, True))
    except Exception as err:
        print(f"yfinance skip: {err}")

    print("=== STRATEGY RUN CARD: SLINGSHOT_PULLBACK_REENTRY (NET OF $7/LOT + SPREAD) ===")
    print(f"{'Symbol':<10} {'Dir':<5} {'Bars':>6} {'Trades':>6} {'Win%':>7} {'NetR':>8} {'ExpR':>7} {'PF':>6} {'DSR':>6}  Verdict")
    all_buy: list[float] = []
    for label, sym, m5, h1, is_fx in datasets:
        if len(m5) < 100 or len(h1) < 30:
            continue
        for d in ("BUY", "SELL"):
            rs = walk_slingshot(sym, m5, h1, d, is_fx_or_metal=is_fx)
            if d == "BUY":
                all_buy.extend(rs)
            n = len(rs)
            w = sum(1 for x in rs if x > 0)
            gw = sum(x for x in rs if x > 0)
            gl = abs(sum(x for x in rs if x < 0))
            pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)
            dsr_raw = deflated_sharpe_ratio(np.array(rs), n_trials=8) if n >= 8 else 0.0
            dsr = float(dsr_raw.get("dsr", 0.0) if isinstance(dsr_raw, dict) else dsr_raw)
            verdict = "PROMOTE_DEMO" if (n >= 5 and pf >= 1.25 and sum(rs) > 0) else "SHADOW_ONLY"
            print(
                f"{label:<10} {d:<5} {len(m5):>6} {n:>6} {(w/n*100 if n else 0):>6.1f}% "
                f"{sum(rs):>+7.2f}R {(sum(rs)/n if n else 0):>+6.2f}R {pf:>6.2f} {dsr:>6.3f}  {verdict}"
            )
    if all_buy:
        n = len(all_buy)
        w = sum(1 for x in all_buy if x > 0)
        gw = sum(x for x in all_buy if x > 0)
        gl = abs(sum(x for x in all_buy if x < 0))
        pf = gw / gl if gl > 0 else 99.0
        dsr_raw = deflated_sharpe_ratio(np.array(all_buy), n_trials=8)
        dsr = float(dsr_raw.get("dsr", 0.0) if isinstance(dsr_raw, dict) else dsr_raw)
        print("-" * 80)
        print(
            f"{'BUY_BOOK':<10} {'BUY':<5} {'ALL':>6} {n:>6} {w/n*100:>6.1f}% "
            f"{sum(all_buy):>+7.2f}R {sum(all_buy)/n:>+6.2f}R {pf:>6.2f} {dsr:>6.3f}  PORTFOLIO_EDGE"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

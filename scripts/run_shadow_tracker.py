#!/usr/bin/env python3
"""
Shadow PnL Tracker CLI — score blocked/vetoed signals and report gate effectiveness.

Usage (from repo root):
    PYTHONPATH=. python scripts/run_shadow_tracker.py [--days 30] [--lookback 96]

Run it periodically (e.g. every few hours via cron / task scheduler). Each run
scores newly-resolved blocked signals (idempotent — a signal is scored once)
and prints the per-gate report:

    avg_shadow_r > 0  → the gate blocked net winners  → COSTING money
    avg_shadow_r < 0  → the gate blocked net losers   → SAVING money
"""

import argparse
import asyncio
import logging
import sys

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("shadow_tracker_cli")


def _is_crypto(symbol: str) -> bool:
    """Binance perp-style quotes only. startswith BTC/ETH/SOL would send
    cTrader BTCUSD/ETHUSD to Binance klines."""
    return (symbol or "").upper().endswith(("USDT", "USDC", "BUSD"))


async def make_bars_fetcher():
    """Bars fetcher routed per asset class (Binance klines / live cTrader trendbars)."""
    from backend.services.binance_market_data import binance_market_data
    from backend.services.ctrader_service import ctrader_service
    from backend.services.shadow_tracker import binance_klines_symbol_for_shadow

    async def fetch(symbol: str):
        if _is_crypto(symbol):
            return await binance_market_data.get_klines(symbol, interval="1h", limit=1500)
        # Standalone CLI runs do not start the Spotware reactor; use real Binance
        # 1h klines for crypto CFDs (BTCUSD/ETHUSD) instead of synthetic bars.
        if not ctrader_service.is_connected:
            bn_sym = binance_klines_symbol_for_shadow(symbol)
            if bn_sym:
                return await binance_market_data.get_klines(bn_sym, interval="1h", limit=1500)
            return []
        bars = ctrader_service.get_trendbars(symbol, "H1", count=500) or []
        return [b for b in bars if isinstance(b, dict) and not b.get("synthetic")]

    return fetch


async def main() -> int:
    parser = argparse.ArgumentParser(description="Shadow PnL tracker")
    parser.add_argument("--days", type=int, default=30, help="report window in days")
    parser.add_argument("--lookback", type=int, default=96, help="signal lookback in hours")
    parser.add_argument("--report-only", action="store_true", help="skip scoring, just print the report")
    args = parser.parse_args()

    from backend.services import shadow_tracker

    shadow_tracker.ensure_shadow_table()

    if not args.report_only:
        fetch = await make_bars_fetcher()
        stats = await shadow_tracker.run_shadow_update(fetch, lookback_hours=args.lookback)
        logger.info(f"shadow update: {stats}")

    report = shadow_tracker.shadow_report(days=args.days)
    if not report:
        print("\nNo shadow outcomes yet — blocked signals need elapsed bars before they can be scored.")
        return 0

    print(f"\n=== SHADOW GATE REPORT (last {args.days}d) ===")
    print(f"{'gate':<22} {'n':>5} {'win%':>7} {'avgR':>8} {'avgPnL%':>9} {'mfeR':>7}  verdict")
    for r in report:
        print(
            f"{r['gate']:<22} {r['blocked_signals']:>5} "
            f"{r['win_rate_if_taken'] * 100:>6.1f}% "
            f"{r['avg_shadow_r']:>+8.3f} {r['avg_shadow_pnl_pct']:>+8.2f}% "
            f"{r['avg_mfe_r']:>+7.2f}  {r['verdict']}"
        )
    print("\nReading: avgR > +0.05 → gate is COSTING (blocked winners); "
          "avgR < -0.05 → gate is SAVING (blocked losers).")
    strat_rows = shadow_tracker.shadow_report_by_strategy(days=args.days)
    if strat_rows:
        print(f"\n=== SHADOW STRATEGIES BY DIRECTION (last {args.days}d) ===")
        print(f"{'strategy':<32} {'dir':<5} {'n':>5} {'win%':>7} {'avgR':>8} {'mfeR':>7}")
        for r in strat_rows:
            print(
                f"{r['strategy']:<32} {r['direction']:<5} {r['n']:>5} "
                f"{r['win_rate'] * 100:>6.1f}% {r['avg_shadow_r']:>+8.3f} {r['avg_mfe_r']:>+7.2f}"
            )
    try:
        from backend.services.shadow_strategy_tracker import get_shadow_summary
        s = get_shadow_summary(windows=(args.days,))
        w = s.get("windows", {}).get(f"{args.days}d", {})
        rows = w.get("by_strategy_symbol", [])
        if rows:
            print(f"\n=== SHADOW STRATEGY OUTCOMES (last {args.days}d) ===")
            print(f"{'strategy':<30} {'symbol':<10} {'n':>4} {'closed':>6} {'win%':>7} {'totR':>8} {'PF':>6}")
            for r in rows:
                pf_s = f"{r['profit_factor']:.2f}" if r.get("profit_factor") is not None else "n/a"
                print(
                    f"{r['strategy']:<30} {r['symbol']:<10} {r['n']:>4} {r['closed_n']:>6} "
                    f"{r['win_rate']*100:>6.1f}% {r['total_r']:>+8.2f} {pf_s:>6}"
                )
    except Exception as _err:
        logger.debug(f"shadow strategy summary skipped: {_err}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

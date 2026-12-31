#!/usr/bin/env python3
"""Backtest the TREND_D1 variants (A, Z9, SHORT4, BENCH) on Binance USDT-perp daily bars.

READ-ONLY / OFFLINE ANALYSIS: uses only public Binance market-data endpoints, writes
nothing to any database and places no orders. Results are reported for the full history
and from --oos-start (default 2025-04-01, where the independent Z9 replication went flat).

    PYTHONPATH=. python scripts/trend_d1_compare.py                       # BTC+ETH, 10% vol target
    PYTHONPATH=. python scripts/trend_d1_compare.py --target-vol 0.25 --real-funding
    PYTHONPATH=. python scripts/trend_d1_compare.py --variants A,Z9,SHORT4,BENCH --json out.json
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone

import httpx
import pandas as pd

from backend.services.trend_d1 import (
    DEFAULT_VARIANTS, OOS_START_DEFAULT, VARIANTS, closed_daily_frame, compare_variants,
)

BASE = "https://fapi.binance.com"


def fetch_klines(client: httpx.Client, symbol: str, start: str) -> list[dict]:
    out: list[dict] = []
    t = int(pd.Timestamp(start, tz="UTC").timestamp() * 1000)
    while True:
        r = client.get(f"{BASE}/fapi/v1/klines", params={"symbol": symbol, "interval": "1d", "startTime": t, "limit": 1500}, timeout=20)
        r.raise_for_status()
        rows = r.json()
        if not rows:
            break
        for k in rows:
            out.append({"date": datetime.fromtimestamp(k[0] / 1000, tz=timezone.utc).isoformat(), "open": float(k[1]), "high": float(k[2]), "low": float(k[3]), "close": float(k[4])})
        if len(rows) < 1500:
            break
        t = rows[-1][0] + 86_400_000
        time.sleep(0.2)
    return out


def fetch_funding_daily(client: httpx.Client, symbol: str, start: str) -> pd.Series:
    """Sum of real funding rates per UTC day (long pays when positive)."""
    t = int(pd.Timestamp(start, tz="UTC").timestamp() * 1000)
    rows: list[dict] = []
    while True:
        r = client.get(f"{BASE}/fapi/v1/fundingRate", params={"symbol": symbol, "startTime": t, "limit": 1000}, timeout=20)
        r.raise_for_status()
        chunk = r.json()
        if not chunk:
            break
        rows += chunk
        if len(chunk) < 1000:
            break
        t = int(chunk[-1]["fundingTime"]) + 1
        time.sleep(0.2)
    s = pd.Series({pd.Timestamp(int(x["fundingTime"]), unit="ms").normalize(): float(x["fundingRate"]) for x in rows}, dtype=float)
    return pd.Series(pd.DataFrame({"t": [pd.Timestamp(int(x["fundingTime"]), unit="ms").normalize() for x in rows], "r": [float(x["fundingRate"]) for x in rows]}).groupby("t")["r"].sum()) if rows else s


def fmt(x, pct=True):
    if x is None:
        return "   n/a"
    return f"{x * 100:6.1f}%" if pct else f"{x:6.2f}"


def print_block(title: str, blk: dict) -> None:
    print(f"\n=== {title} ===")
    print(f"{'variant':8} {'book/sym':8} {'days':>5} {'cum':>8} {'CAGR':>8} {'vol':>7} {'Sharpe':>7} {'maxDD':>7} {'expo':>6} {'entries':>7}")
    for v, per in blk.items():
        for sym, st in per.items():
            if "sharpe" not in st:
                print(f"{v:8} {sym:8} {st.get('days', 0):5d}  (too few days)")
                continue
            print(f"{v:8} {sym[:8]:8} {st['days']:5d} {fmt(st['cum_ret'])} {fmt(st['cagr'])} {fmt(st['vol'])} {fmt(st['sharpe'], False)} {fmt(st['max_dd'])} {st.get('avg_exposure', 0):6.2f} {st.get('entries', 0):7d}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--symbols", default="BTCUSDT,ETHUSDT")
    ap.add_argument("--variants", default=",".join(DEFAULT_VARIANTS))
    ap.add_argument("--target-vol", type=float, default=0.10, help="0.10-0.25 (default 0.10)")
    ap.add_argument("--max-lev", type=float, default=2.0)
    ap.add_argument("--band", type=float, default=0.20)
    ap.add_argument("--fee", type=float, default=0.0005, help="per unit turnover (default 5 bp, matches the sleeve)")
    ap.add_argument("--fund-ann", type=float, default=0.10, help="flat annual funding assumption when --real-funding is off")
    ap.add_argument("--real-funding", action="store_true", help="use actual Binance funding history instead of the flat assumption")
    ap.add_argument("--start", default="2019-09-01")
    ap.add_argument("--oos-start", default=OOS_START_DEFAULT)
    ap.add_argument("--json", default="", help="write the full result to this path")
    a = ap.parse_args()
    if not (0.10 <= a.target_vol <= 0.25):
        print("target vol must be within 0.10-0.25", file=sys.stderr)
        return 2
    variants = [v.strip().upper() for v in a.variants.split(",") if v.strip()]
    bad = [v for v in variants if v not in VARIANTS]
    if bad:
        print(f"unknown variants {bad}; choose from {sorted(VARIANTS)}", file=sys.stderr)
        return 2

    frames, funding = {}, {}
    now = datetime.now(timezone.utc)
    with httpx.Client() as c:
        for sym in [x.strip().upper() for x in a.symbols.split(",") if x.strip()]:
            frames[sym] = closed_daily_frame(fetch_klines(c, sym, a.start), now)
            if a.real_funding:
                funding[sym] = fetch_funding_daily(c, sym, a.start)
            print(f"{sym}: {len(frames[sym])} closed daily bars {frames[sym].index[0].date()} .. {frames[sym].index[-1].date()}")
    res = compare_variants(frames, variants=variants, target_vol=a.target_vol, max_lev=a.max_lev, band=a.band, fee=a.fee,
                           fund_ann=a.fund_ann, funding=funding or None, oos_start=a.oos_start)
    print(f"\ntarget vol {a.target_vol:.0%}, max lev {a.max_lev}, band {a.band:.0%}, fee {a.fee * 1e4:.0f} bp/turnover, "
          f"funding: {'REAL' if a.real_funding else f'flat {a.fund_ann:.0%}/yr'}")
    print_block("FULL HISTORY", res["full"])
    print_block(f"OUT OF SAMPLE from {a.oos_start}", res["oos"])
    print("\n=== vs BENCH (vol-scaled always-long), equal-weight book ===")
    for label, d in res["vs_bench"].items():
        for v, x in d.items():
            print(f"{label:5} {v:7} sharpe_diff {x['sharpe_diff']:+.2f}  maxDD_diff {x['max_dd_diff'] * 100:+.1f}pp  cum_ret_diff {x['cum_ret_diff'] * 100:+.1f}pp  "
                  f"beats_bench_sharpe={x['beats_bench_on_sharpe']} lower_dd={x['lower_dd_than_bench']}")
    if a.json:
        res = {k: v for k, v in res.items() if k != "daily"}
        with open(a.json, "w") as fh:
            json.dump(res, fh, indent=2, default=lambda o: None if o != o else float(o))
        print(f"\nwrote {a.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

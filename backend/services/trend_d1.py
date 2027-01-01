"""
TREND_D1_ENSEMBLE — daily BTC/ETH Donchian trend, PAPER-ONLY sleeve ("Variant A")
=================================================================================

What it is
----------
Long-only daily Donchian-breakout ensemble (lookbacks 10/20/30/60/90 days, exit at
the L/2-day low), volatility-targeted (default 10% annualised per asset), 2x
leverage cap, 20% rebalance band, next-bar execution. This is exactly the "C1"
spec from the 2026-10-19 strategy research (see ``docs/ops/trend_d1_paper_sleeve.md``).

It is a **risk-managed trend / beta sleeve, not proven alpha** (OOS Sharpe ~0.4,
t < 1). The point of running it on paper is *implementation fidelity*: does the
live paper ledger (real prices, fees, slippage and real Binance funding) track the
backtest replayed on the same days?

Variants (all paper, each with its own isolated sub-account per symbol)
----------------------------------------------------------------------
* ``A``     — Variant A, the approved sleeve: lookbacks 10/20/30/60/90, exit when
              close < prior L/2-day low, size = signal * target_vol / 20d vol.
* ``Z9``    — Zarattini-Pagani-Barbon "nine-model" ensemble: lookbacks 5/10/20/30/60/
              90/150/250/360, exit when close < a channel-MIDPOINT trailing stop that
              only ratchets up, size = signal * target_vol / 90d vol.
* ``BENCH`` — control: vol-scaled ALWAYS-LONG (no trend gate), same 90d-vol sizing
              and band as Z9. If the trend gate is not beating this, the "edge" is
              just beta + vol scaling.
The 2026-10 independent replication of Z9 had an out-of-sample (Apr 2025-Oct 2026)
BTC Sharpe of only ~0.05 while sidestepping a ~53% drawdown, so every comparison is
reported both over the full history and from ``TREND_D1_OOS_START`` (2025-04-01).

Hard safety properties (paper only)
-----------------------------------
* This module contains NO broker / order-placement code. It never imports the
  Binance futures service, ctrader, the unified router, the trading loop or the
  sentry modules. It only reads PUBLIC Binance market data (klines, ticker price,
  funding history) and writes its own isolated tables (``trend_d1_*``).
* The sleeve is NOT written into ``trades`` / ``paper_*`` so position caps, closers,
  syncers, equity scopes and the known-unreliable paper $PnL accounting can never
  see it, and it can never see them.
* ``TREND_D1_PAPER_ONLY`` must be ``true`` (default). Any other value makes the
  scheduler refuse to start. There is no code path that places a real order.
* Disabled by default (``TREND_D1_ENABLED=false``).

Design
------
* Pure functions (signal, band, replay) — unit-testable, no I/O.
* ``TrendD1Sleeve`` does all I/O through injected providers (market data) and a
  SQLAlchemy session factory, so tests run offline against a temp DB.
* Idempotent / restart-safe: the decision for a given closed daily bar is taken at
  most once (``last_decision_date``); missed days are marked on catch-up.
* Every closed UTC day each symbol gets a ``trend_d1_daily`` row with the paper
  return, the backtest-replay return for the same day, and the difference in bp.
  ``summarize()`` turns that into the 90-day review (tracking error, drawdown vs
  the 12% kill line, 90-day return vs the backtest 5th percentile, trade PF, fees,
  real funding vs backtest-assumed funding).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional, Sequence

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

STRATEGY_TAG = "TREND_D1_ENSEMBLE"
DAY_MS = 86_400_000
# A day-mark is "tracking-OK" when the median |paper - backtest| daily return is below this.
TRACKING_TOL_BP = 10.0
MIN_DAYS_FOR_TRACKING_VERDICT = 20
REVIEW_DAYS = 90
# run_once statuses that justify a retry in 10 minutes rather than waiting until tomorrow
RETRY_STATUSES = frozenset({"no_data", "no_price", "error"})
OOS_START_DEFAULT = "2025-04-01"


@dataclass(frozen=True)
class VariantSpec:
    name: str
    description: str
    lookbacks: tuple[int, ...]
    exit_mode: str            # "half" | "midpoint_ratchet" | "none" (always long)
    vol_window: int


VARIANTS: dict[str, VariantSpec] = {
    "A": VariantSpec("A", "Donchian ensemble 10-90d, exit at L/2-day low, 20d vol", (10, 20, 30, 60, 90), "half", 20),
    "Z9": VariantSpec("Z9", "Zarattini nine-model 5-360d, ratcheting midpoint trail, 90d vol", (5, 10, 20, 30, 60, 90, 150, 250, 360), "midpoint_ratchet", 90),
    "SHORT4": VariantSpec("SHORT4", "Short lookbacks 5/10/20/30 with ratcheting midpoint trail, 90d vol", (5, 10, 20, 30), "midpoint_ratchet", 90),
    "CTREND": VariantSpec("CTREND", "Multi-horizon vol-scaled momentum trend gate (7/21/60/120d), 30d vol", (7, 21, 60, 120), "ctrend", 30),
    "BENCH": VariantSpec("BENCH", "Vol-scaled always-long benchmark (no trend gate), 90d vol", (), "none", 90),
}
DEFAULT_VARIANTS = ("A", "Z9", "BENCH")


def _truthy(v: Optional[str], default: bool = False) -> bool:
    if v is None or str(v).strip() == "":
        return default
    return str(v).strip().lower() in ("1", "true", "yes", "on")


# ═══════════════════════════════════════════════════════════════════════════
# Config
# ═══════════════════════════════════════════════════════════════════════════
@dataclass(frozen=True)
class TrendD1Config:
    enabled: bool = False
    paper_only: bool = True
    symbols: tuple[str, ...] = ("BTCUSDT", "ETHUSDT")
    variants: tuple[str, ...] = DEFAULT_VARIANTS
    oos_start: str = OOS_START_DEFAULT
    target_vol: float = 0.10          # annualised vol target PER ASSET sub-account (allowed 0.10-0.25)
    max_lev: float = 2.0              # cap on notional / sub-account equity
    band: float = 0.20                # rebalance only if target moves > 20% of current
    start_equity: float = 10_000.0    # virtual USD PER VARIANT, split equally across symbols
    fee_rate: float = 0.0005          # taker fee per unit notional traded (matches backtest)
    slippage: float = 0.0002          # adverse slippage applied to the fill price
    bt_fund_ann: float = 0.10         # flat funding the BACKTEST assumes (real funding is used on paper)
    run_hour_utc: int = 0
    run_minute_utc: int = 5
    kill_dd: float = 0.12             # sleeve drawdown kill line (research Variant A)
    kill_enforce: bool = False        # False: only flag it; True: halt + flatten the paper sleeve
    log_path: str = ""                # optional JSONL audit log (one line per run)

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "TrendD1Config":
        e = os.environ if env is None else env

        def f(name: str, default: float) -> float:
            raw = e.get(name)
            return float(raw) if raw not in (None, "") else default

        syms = tuple(s.strip().upper() for s in e.get("TREND_D1_SYMBOLS", "BTCUSDT,ETHUSDT").split(",") if s.strip())
        variants = tuple(v.strip().upper() for v in e.get("TREND_D1_VARIANTS", ",".join(DEFAULT_VARIANTS)).split(",") if v.strip())
        cfg = cls(
            enabled=_truthy(e.get("TREND_D1_ENABLED"), False),
            paper_only=_truthy(e.get("TREND_D1_PAPER_ONLY"), True),
            symbols=syms,
            variants=variants,
            oos_start=(e.get("TREND_D1_OOS_START") or OOS_START_DEFAULT).strip(),
            target_vol=f("TREND_D1_TARGET_VOL", 0.10),
            max_lev=f("TREND_D1_MAX_LEV", 2.0),
            band=f("TREND_D1_REBAL_BAND", 0.20),
            start_equity=f("TREND_D1_START_EQUITY", 10_000.0),
            fee_rate=f("TREND_D1_FEE_RATE", 0.0005),
            slippage=f("TREND_D1_SLIPPAGE", 0.0002),
            bt_fund_ann=f("TREND_D1_BT_FUND_ANN", 0.10),
            run_hour_utc=int(f("TREND_D1_RUN_HOUR_UTC", 0)),
            run_minute_utc=int(f("TREND_D1_RUN_MINUTE_UTC", 5)),
            kill_dd=f("TREND_D1_KILL_DD", 0.12),
            kill_enforce=_truthy(e.get("TREND_D1_KILL_ENFORCE"), False),
            log_path=(e.get("TREND_D1_LOG_PATH") or "").strip(),
        )
        cfg.validate()
        return cfg

    def validate(self) -> None:
        if not self.symbols:
            raise ValueError("TREND_D1_SYMBOLS is empty")
        if not self.variants or any(v not in VARIANTS for v in self.variants):
            raise ValueError(f"TREND_D1_VARIANTS must be a subset of {sorted(VARIANTS)}")
        if len(set(self.variants)) != len(self.variants):
            raise ValueError("TREND_D1_VARIANTS has duplicates")
        if not (0.10 <= self.target_vol <= 0.25):
            raise ValueError("TREND_D1_TARGET_VOL must be within 0.10-0.25 (modest vol targets only)")
        pd.Timestamp(self.oos_start)  # raises on a bad date
        if not (0 < self.max_lev <= 5.0):
            raise ValueError("TREND_D1_MAX_LEV must be in (0, 5]")
        if self.band < 0:
            raise ValueError("TREND_D1_REBAL_BAND must be >= 0")
        if self.start_equity <= 0:
            raise ValueError("TREND_D1_START_EQUITY must be > 0")
        if not (0 <= self.fee_rate < 0.01) or not (0 <= self.slippage < 0.01):
            raise ValueError("fee_rate / slippage out of sane range")
        if not (0 <= self.run_hour_utc < 24 and 0 <= self.run_minute_utc < 60):
            raise ValueError("TREND_D1_RUN_HOUR_UTC / RUN_MINUTE_UTC out of range")

    def min_history_bars(self, variant: str) -> int:
        v = VARIANTS[variant]
        return max(v.lookbacks or (2,)) + v.vol_window + 30


# ═══════════════════════════════════════════════════════════════════════════
# Pure strategy functions (same maths as the research backtest `c1`)
# ═══════════════════════════════════════════════════════════════════════════
def closed_daily_frame(bars: Sequence[Mapping[str, Any]], now: datetime) -> pd.DataFrame:
    """Binance 1d bars -> DataFrame indexed by UTC bar-open date, with the still-forming bar dropped."""
    rows = []
    for b in bars:
        ts = pd.Timestamp(b["date"])
        ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
        rows.append((ts.tz_localize(None), float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"])))
    if not rows:
        return pd.DataFrame(columns=["open", "high", "low", "close"], dtype=float)
    df = pd.DataFrame(rows, columns=["t", "open", "high", "low", "close"]).drop_duplicates("t").set_index("t").sort_index()
    now_utc = now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    today = pd.Timestamp(now_utc.replace(tzinfo=None)).normalize()
    return df[df.index < today]  # a bar is closed only once the next UTC day has begun


def _state_half(df: pd.DataFrame, L: int) -> pd.Series:
    """Variant A state: enter on close > prior L-day high, exit on close < prior L/2-day low."""
    c = df["close"]
    hh = df["high"].rolling(L).max().shift(1)
    ll = df["low"].rolling(max(L // 2, 1)).min().shift(1)
    s = pd.Series(np.nan, index=c.index)
    s[c > hh] = 1.0
    s[c < ll] = 0.0
    return s.ffill().fillna(0.0)


def _state_midpoint_ratchet(df: pd.DataFrame, L: int) -> pd.Series:
    """Zarattini state: enter on close > prior L-day high; once long, a trailing stop at the
    L-day channel MIDPOINT that can only move up; exit on close < stop."""
    c = df["close"].values
    upper = df["high"].rolling(L).max().shift(1).values
    lower = df["low"].rolling(L).min().shift(1).values
    mid = (upper + lower) / 2.0
    out = np.zeros(len(c))
    in_pos = False
    trail = -np.inf
    for i in range(len(c)):
        if np.isnan(mid[i]):
            continue
        if not in_pos:
            if c[i] > upper[i]:
                in_pos = True
                trail = mid[i]
        else:
            trail = max(trail, mid[i])
            if c[i] < trail:
                in_pos = False
                trail = -np.inf
        out[i] = 1.0 if in_pos else 0.0
    return pd.Series(out, index=df.index)


def _state_ctrend(df: pd.DataFrame, lookbacks: Sequence[int], vol_window: int) -> pd.Series:
    """Multi-horizon vol-scaled momentum score clipped to [0, 1] (cash when <= 0)."""
    c = df["close"]
    daily_vol = np.log(c).diff().rolling(vol_window).std().replace(0.0, np.nan)
    parts = []
    for L in lookbacks:
        horizon_vol = daily_vol * math.sqrt(max(int(L), 1))
        z = (c.pct_change(int(L)) / horizon_vol).replace([np.inf, -np.inf], np.nan)
        parts.append(z)
    if not parts:
        return pd.Series(0.0, index=df.index)
    score = pd.concat(parts, axis=1).mean(axis=1)
    # Smoothly map positive multi-horizon z-score [0..2] -> [0..1]; bear/flat -> 0 (cash)
    return (score / 2.0).clip(lower=0.0, upper=1.0).fillna(0.0)


def ensemble_signal(df: pd.DataFrame, spec: "VariantSpec | Sequence[int]") -> pd.Series:
    """Mean of per-lookback 0/1 states (``none`` exit mode = always long, the benchmark)."""
    if not isinstance(spec, VariantSpec):  # backwards-compatible: plain lookbacks => Variant A rule
        spec = VariantSpec("custom", "", tuple(spec), "half", 20)
    if spec.exit_mode == "none":
        return pd.Series(1.0, index=df.index)
    if spec.exit_mode == "ctrend":
        return _state_ctrend(df, spec.lookbacks, spec.vol_window)
    fn = _state_half if spec.exit_mode == "half" else _state_midpoint_ratchet
    return pd.concat([fn(df, L) for L in spec.lookbacks], axis=1).mean(axis=1)


def target_weights(df: pd.DataFrame, spec: "VariantSpec | Sequence[int]", target_vol: float, max_lev: float) -> pd.Series:
    """Raw (pre-band) notional/equity target at each bar's close: signal * vol_target / realised_vol, capped."""
    if not isinstance(spec, VariantSpec):
        spec = VariantSpec("custom", "", tuple(spec), "half", 20)
    s = ensemble_signal(df, spec)
    rv = np.log(df["close"]).diff().rolling(spec.vol_window).std() * math.sqrt(365)
    tgt = (s * target_vol / rv).clip(upper=max_lev)
    return tgt.replace([np.inf, -np.inf], max_lev).fillna(0.0)


def step_band(cur: float, x: float, band: float) -> float:
    """One step of the rebalance-band filter (identical to the research loop)."""
    if (cur == 0 and x > 0) or x == 0 or (cur > 0 and abs(x - cur) / cur > band):
        return float(x)
    return float(cur)


def apply_band(tgt: Sequence[float], band: float, init: float = 0.0) -> list[float]:
    cur = init
    out = []
    for x in tgt:
        cur = step_band(cur, float(x), band)
        out.append(cur)
    return out


def replay(
    df: pd.DataFrame,
    *,
    spec: "VariantSpec | Sequence[int]",
    target_vol: float,
    max_lev: float,
    band: float,
    fee: float,
    fund_ann: float,
    funding_daily: Optional[pd.Series] = None,
) -> pd.DataFrame:
    """The backtest, replayed on `df` (closed bars only).

    ``cur`` is the band-filtered weight DECIDED at each bar's close; ``pos`` is the weight
    HELD during that bar (decision shifted one bar = next-bar execution). ``r`` is the
    backtest daily return: pos*ret - turnover*fee - funding, where funding is a flat
    ``fund_ann``/365 per day unless a real per-day funding-rate series is supplied.
    """
    tgt = target_weights(df, spec, target_vol, max_lev)
    cur = pd.Series(apply_band(tgt.values, band), index=df.index)
    pos = cur.shift(1).fillna(0.0)
    ret = df["close"].pct_change()
    turn = pos.diff().abs().fillna(0.0)
    if funding_daily is not None:
        funding = pos * funding_daily.reindex(df.index).fillna(fund_ann / 365.0)
    else:
        funding = pos * fund_ann / 365.0
    r = pos * ret - turn * fee - funding
    return pd.DataFrame({"close": df["close"], "ret": ret, "tgt": tgt, "cur": cur, "pos": pos, "turn": turn, "funding": funding, "r": r})


def perf_stats(r: pd.Series, pos: Optional[pd.Series] = None, ann: int = 365) -> dict:
    """Standard performance block for a daily return series (used by the variant comparison)."""
    r = r.dropna()
    n = len(r)
    if n < 30 or r.std() == 0:
        return {"days": n}
    eq = (1 + r).cumprod()
    out = {
        "days": n,
        "cum_ret": float(eq.iloc[-1] - 1),
        "cagr": float(eq.iloc[-1] ** (ann / n) - 1),
        "vol": float(r.std() * math.sqrt(ann)),
        "sharpe": float(r.mean() / r.std() * math.sqrt(ann)),
        "max_dd": _max_dd(r),
        "worst_day": float(r.min()),
    }
    if pos is not None:
        p = pos.reindex(r.index).fillna(0.0)
        out["avg_exposure"] = float(p.mean())
        out["entries"] = int(((p > 0) & (p.shift(1).fillna(0.0) == 0)).sum())
        out["turnover_per_year"] = float(p.diff().abs().fillna(0.0).sum() / n * ann)
    return out


def compare_variants(
    frames: Mapping[str, pd.DataFrame],
    *,
    variants: Sequence[str] = DEFAULT_VARIANTS,
    target_vol: float = 0.10,
    max_lev: float = 2.0,
    band: float = 0.20,
    fee: float = 0.0005,
    fund_ann: float = 0.10,
    funding: Optional[Mapping[str, pd.Series]] = None,
    oos_start: str = OOS_START_DEFAULT,
) -> dict:
    """Backtest every variant on every symbol (+ the equal-weight book), full history and from `oos_start`.

    Returns {"full"|"oos": {variant: {symbol|"BOOK": perf_stats}}, "vs_bench": ..., "daily": {variant: Series}}.
    ``frames`` are closed-bar frames from :func:`closed_daily_frame`.
    """
    series: dict[str, dict[str, pd.DataFrame]] = {}
    for v in variants:
        series[v] = {
            sym: replay(df, spec=VARIANTS[v], target_vol=target_vol, max_lev=max_lev, band=band, fee=fee, fund_ann=fund_ann,
                        funding_daily=(funding or {}).get(sym))
            for sym, df in frames.items()
        }
    cut = pd.Timestamp(oos_start)
    out: dict[str, Any] = {"oos_start": oos_start, "target_vol": target_vol, "full": {}, "oos": {}, "vs_bench": {}}
    book: dict[str, pd.Series] = {}
    for v in variants:
        syms = series[v]
        book_r = pd.concat([x["r"] for x in syms.values()], axis=1).mean(axis=1, skipna=False).dropna()
        book_pos = pd.concat([x["pos"] for x in syms.values()], axis=1).mean(axis=1)
        book[v] = book_r
        for label, sl in (("full", slice(None)), ("oos", slice(cut, None))):
            blk = {sym: perf_stats(x["r"].loc[sl], x["pos"].loc[sl]) for sym, x in syms.items()}
            blk["BOOK"] = perf_stats(book_r.loc[sl], book_pos.loc[sl])
            out[label][v] = blk
    if "BENCH" in book:
        for v in variants:
            if v == "BENCH":
                continue
            for label, sl in (("full", slice(None)), ("oos", slice(cut, None))):
                a, b = out[label][v]["BOOK"], out[label]["BENCH"]["BOOK"]
                if "sharpe" in a and "sharpe" in b:
                    out["vs_bench"].setdefault(label, {})[v] = {
                        "sharpe_diff": a["sharpe"] - b["sharpe"],
                        "max_dd_diff": a["max_dd"] - b["max_dd"],
                        "cum_ret_diff": a["cum_ret"] - b["cum_ret"],
                        "beats_bench_on_sharpe": bool(a["sharpe"] > b["sharpe"]),
                        "lower_dd_than_bench": bool(a["max_dd"] < b["max_dd"]),
                    }
    out["daily"] = book
    return out


def rolling_window_p5(r: pd.Series, window: int = REVIEW_DAYS) -> Optional[float]:
    """5th percentile of rolling `window`-day compounded backtest returns (None if too little history)."""
    r = r.dropna()
    if len(r) < window + 30:
        return None
    comp = np.expm1(np.log1p(r.clip(lower=-0.99)).rolling(window).sum()).dropna()
    return float(comp.quantile(0.05)) if len(comp) >= 30 else None


def seconds_until_next_run(now: datetime, hour: int, minute: int) -> float:
    now = now.astimezone(timezone.utc)
    nxt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if nxt <= now:
        nxt += timedelta(days=1)
    return max((nxt - now).total_seconds(), 1.0)


def _utc(ts: datetime) -> datetime:
    """DB drivers (SQLite) hand back naive datetimes; they are always stored as UTC."""
    return ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts.astimezone(timezone.utc)


def _clean(v: Any) -> Any:
    if isinstance(v, (float, np.floating)):
        return None if (math.isnan(v) or math.isinf(v)) else float(v)
    if isinstance(v, (np.integer,)):
        return int(v)
    return v


# ═══════════════════════════════════════════════════════════════════════════
# Market data (public endpoints only)
# ═══════════════════════════════════════════════════════════════════════════
class BinanceMarketAdapter:
    """Thin adapter over the shared public-data service. No API keys, no orders."""

    def __init__(self, service: Any = None):
        self._svc = service

    def _service(self) -> Any:
        if self._svc is None:
            from backend.services.binance_market_data import binance_market_data

            self._svc = binance_market_data
        return self._svc

    async def klines(self, symbol: str, limit: int = 1500) -> list[dict]:
        return await self._service().get_klines(symbol, "1d", limit) or []

    async def price(self, symbol: str) -> Optional[float]:
        data = await self._service()._request("/fapi/v1/ticker/price", {"symbol": symbol})
        try:
            return float(data["price"])
        except (TypeError, KeyError, ValueError):
            return None

    async def funding(self, symbol: str, start_ms: int) -> list[dict]:
        data = await self._service()._request("/fapi/v1/fundingRate", {"symbol": symbol, "startTime": int(start_ms), "limit": 1000})
        return data if isinstance(data, list) else []


# ═══════════════════════════════════════════════════════════════════════════
# The sleeve
# ═══════════════════════════════════════════════════════════════════════════
class TrendD1Sleeve:
    def __init__(self, cfg: TrendD1Config, market: Any = None, session_factory: Any = None):
        cfg.validate()
        self.cfg = cfg
        self.market = market or BinanceMarketAdapter()
        if session_factory is None:
            from backend.database.connection import SessionLocal

            session_factory = SessionLocal
        self._sf = session_factory

    # ── scheduling ───────────────────────────────────────────────────────
    async def run_loop(self, startup_delay_s: float = 45.0) -> None:
        if not self.cfg.paper_only:
            logger.error("TREND_D1 refusing to start: TREND_D1_PAPER_ONLY is not true (this sleeve is paper-only by design)")
            return
        logger.info(
            "TREND_D1 paper sleeve starting: variants=%s symbols=%s target_vol=%.2f max_lev=%.1f band=%.2f daily run %02d:%02d UTC (PAPER ONLY, no orders)",
            ",".join(self.cfg.variants), ",".join(self.cfg.symbols), self.cfg.target_vol, self.cfg.max_lev, self.cfg.band,
            self.cfg.run_hour_utc, self.cfg.run_minute_utc,
        )
        await asyncio.sleep(startup_delay_s)
        while True:
            retry = False
            try:
                res = await self.run_once()
                retry = any(r.get("status") in RETRY_STATUSES for r in res.values())
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("TREND_D1 run failed")
                retry = True
            wait = 600.0 if retry else seconds_until_next_run(datetime.now(timezone.utc), self.cfg.run_hour_utc, self.cfg.run_minute_utc)
            await asyncio.sleep(wait)

    # ── one pass over all symbols x variants ─────────────────────────────
    async def run_once(self, now: Optional[datetime] = None) -> dict[str, dict]:
        """Result keys are ``"<VARIANT>:<SYMBOL>"`` plus ``"_sleeve"``."""
        if not self.cfg.paper_only:
            raise RuntimeError("TREND_D1_PAPER_ONLY must be true")
        now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        out: dict[str, dict] = {}
        for sym in self.cfg.symbols:
            try:
                bars = await self.market.klines(sym, 1500)
                if not bars:
                    out.update({f"{v}:{sym}": {"status": "no_data"} for v in self.cfg.variants})
                    continue
                price = await self.market.price(sym)
                if not price or price <= 0:
                    out.update({f"{v}:{sym}": {"status": "no_price"} for v in self.cfg.variants})
                    continue
                start_ms = await asyncio.to_thread(self._funding_start_ms, sym, now)
                funding = await self.market.funding(sym, start_ms)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("TREND_D1 data fetch for %s failed", sym)
                out.update({f"{v}:{sym}": {"status": "error", "error": str(exc)[:200]} for v in self.cfg.variants})
                continue
            for v in self.cfg.variants:
                try:
                    out[f"{v}:{sym}"] = await asyncio.to_thread(self._apply, v, sym, bars, float(price), funding, now)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # never let paper logic take down the supervisor
                    logger.exception("TREND_D1 %s %s failed", v, sym)
                    out[f"{v}:{sym}"] = {"status": "error", "error": str(exc)[:200]}
        try:
            kill = await asyncio.to_thread(self._check_kill)
        except Exception:
            logger.exception("TREND_D1 kill check failed")
            kill = {"error": True}
        out["_sleeve"] = {"status": "ok", **kill}
        self._write_log({"ts": now.isoformat(), "event": "run", "result": out})
        return out

    # ── helpers ──────────────────────────────────────────────────────────
    def _funding_start_ms(self, symbol: str, now: datetime) -> int:
        from backend.database.models import TrendD1State

        with self._sf() as s:
            cursors = [int(st.funding_cursor_ms) for st in s.query(TrendD1State).filter(TrendD1State.symbol == symbol).all() if st.funding_cursor_ms]
        if cursors:
            return min(cursors) + 1
        return int(now.timestamp() * 1000)  # fresh sleeve: only accrue funding from now on

    def _write_log(self, payload: dict) -> None:
        logger.info("TREND_D1 %s", json.dumps(payload, default=_clean, sort_keys=True)[:2000])
        if not self.cfg.log_path:
            return
        try:
            os.makedirs(os.path.dirname(self.cfg.log_path) or ".", exist_ok=True)
            with open(self.cfg.log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, default=_clean, sort_keys=True) + "\n")
        except OSError:
            logger.warning("TREND_D1 could not append to %s", self.cfg.log_path)

    @staticmethod
    def _accrue_funding(st: Any, events: Sequence[Mapping[str, Any]], *, from_ms: int, to_ms_exclusive: int, fallback_price: float) -> float:
        """Pay/receive real funding on the CURRENT units for events in [from_ms, to_ms_exclusive). Returns USD paid (+ = paid)."""
        paid = 0.0
        for ev in sorted(events, key=lambda e: int(e["fundingTime"])):
            t = int(ev["fundingTime"])
            if t < from_ms or t >= to_ms_exclusive:
                continue
            if st.funding_cursor_ms and t <= int(st.funding_cursor_ms):
                continue
            mark = float(ev.get("markPrice") or 0.0) or fallback_price
            pay = st.units * mark * float(ev["fundingRate"])  # long pays when rate > 0
            st.cash -= pay
            paid += pay
            st.funding_cursor_ms = t
        return paid

    # ── the core: mark closed days, then take (at most) one decision ─────
    def _apply(self, variant: str, symbol: str, bars: Sequence[Mapping[str, Any]], price: float, funding: Sequence[Mapping[str, Any]], now: datetime) -> dict:
        from backend.database.models import TrendD1Daily, TrendD1Fill, TrendD1State

        cfg = self.cfg
        spec = VARIANTS[variant]
        df = closed_daily_frame(bars, now)
        need = cfg.min_history_bars(variant)
        if len(df) < need:
            return {"status": "insufficient_history", "bars": int(len(df)), "need": need}
        rp = replay(df, spec=spec, target_vol=cfg.target_vol, max_lev=cfg.max_lev, band=cfg.band, fee=cfg.fee_rate, fund_ann=cfg.bt_fund_ann)
        last_date = df.index[-1].strftime("%Y-%m-%d")
        now_ms = int(now.timestamp() * 1000)
        per_sym_equity = cfg.start_equity / len(cfg.symbols)
        info: dict[str, Any] = {"status": "ok", "variant": variant, "bar": last_date}

        with self._sf() as s:
            st = s.get(TrendD1State, (variant, symbol))
            fresh = st is None
            if fresh:
                st = TrendD1State(
                    variant=variant, symbol=symbol, cash=per_sym_equity, units=0.0, target_weight=0.0, start_equity=per_sym_equity,
                    peak_equity=per_sym_equity, last_equity=per_sym_equity, last_marked_date=last_date,
                    last_decision_date=None, started_date=last_date, trip_id=0, trip_start_cash=None,
                    funding_cursor_ms=now_ms, halted=False,
                )
                s.add(st)
            funding_total = 0.0

            # 1) mark every closed day we have not marked yet (units are constant across them)
            if not fresh:
                fees_by_date: dict[str, float] = {}
                for f in s.query(TrendD1Fill).filter(TrendD1Fill.variant == variant, TrendD1Fill.symbol == symbol).all():
                    k = _utc(f.ts).strftime("%Y-%m-%d")
                    fees_by_date[k] = fees_by_date.get(k, 0.0) + float(f.fee)
                for d, row in df[df.index.strftime("%Y-%m-%d") > (st.last_marked_date or "")].iterrows():
                    d_str = d.strftime("%Y-%m-%d")
                    d_start = int(d.replace(tzinfo=timezone.utc).timestamp() * 1000)
                    paid = self._accrue_funding(st, funding, from_ms=d_start, to_ms_exclusive=d_start + DAY_MS, fallback_price=float(row["close"]))
                    equity = st.cash + st.units * float(row["close"])
                    prev_eq = st.last_equity or per_sym_equity
                    paper_ret = equity / prev_eq - 1.0
                    rr = rp.loc[d]
                    replay_ret = None if pd.isna(rr["r"]) else float(rr["r"])
                    if not s.query(TrendD1Daily).filter(TrendD1Daily.variant == variant, TrendD1Daily.symbol == symbol, TrendD1Daily.date == d_str).first():
                        s.add(TrendD1Daily(
                            variant=variant, symbol=symbol, date=d_str, close=float(row["close"]), target_weight=float(st.target_weight),
                            replay_weight=float(rr["pos"]), equity=float(equity), paper_ret=float(paper_ret), replay_ret=replay_ret,
                            delta_bp=None if replay_ret is None else float((paper_ret - replay_ret) * 1e4),
                            fees=float(fees_by_date.get(d_str, 0.0)), funding_paid=float(paid), replay_funding_assumed=float(rr["funding"]),
                        ))
                    st.last_equity = float(equity)
                    st.peak_equity = max(float(st.peak_equity or 0.0), float(equity))
                    st.last_marked_date = d_str
                    funding_total += paid
                info["marked_through"] = st.last_marked_date

            st.bt_p5_90d = rolling_window_p5(rp["r"])

            # 2) the decision for the newly closed bar (once per bar)
            if st.last_decision_date != last_date:
                paid_now = 0.0 if fresh else self._accrue_funding(st, funding, from_ms=0, to_ms_exclusive=now_ms + 1, fallback_price=price)
                x = float(rp["tgt"].iloc[-1])
                new_w = float(rp["cur"].iloc[-1]) if fresh else step_band(float(st.target_weight), x, cfg.band)
                if st.halted:
                    new_w = 0.0
                eq_now = st.cash + st.units * price
                old_w = float(st.target_weight)
                fill_info = None
                if eq_now > 0 and abs(new_w - old_w) > 1e-12:
                    target_units = max(new_w * eq_now / price, 0.0)
                    delta = target_units - st.units
                    if abs(delta) * price > 1e-6:
                        was_flat = st.units <= 1e-12
                        fill_px = price * (1 + cfg.slippage) if delta > 0 else price * (1 - cfg.slippage)
                        fee = abs(delta) * fill_px * cfg.fee_rate
                        if was_flat:
                            st.trip_id = int(st.trip_id or 0) + 1
                            st.trip_start_cash = st.cash
                        st.cash = st.cash - delta * fill_px - fee
                        st.units = target_units
                        is_exit = target_units <= 1e-12
                        action = "ENTRY" if was_flat else ("EXIT" if is_exit else ("ADD" if delta > 0 else "REDUCE"))
                        if is_exit:
                            st.units = 0.0
                        s.add(TrendD1Fill(
                            ts=now, variant=variant, symbol=symbol, action=action, bootstrap=bool(fresh), qty=float(delta), ref_price=price,
                            fill_price=float(fill_px), fee=float(fee), weight_before=float(old_w), weight_after=float(new_w),
                            equity=float(st.cash + st.units * price), trip_id=int(st.trip_id or 0),
                            trip_pnl=float(st.cash - (st.trip_start_cash or st.cash)) if is_exit else None,
                        ))
                        fill_info = {"action": action, "qty": float(delta), "fill_price": float(fill_px), "fee": float(fee)}
                st.target_weight = new_w
                st.last_decision_date = last_date
                funding_total += paid_now
                info["decision"] = {"raw_target": x, "weight_before": old_w, "weight_after": new_w, "bootstrap": bool(fresh), "halted": bool(st.halted), "fill": fill_info}
            else:
                info["decision"] = "already_done_for_bar"

            info.update({"equity": float(st.cash + st.units * price), "units": float(st.units), "funding_paid_usd": float(funding_total), "price": price})
            s.commit()
        self._write_log({"ts": now.isoformat(), "event": "symbol", "symbol": symbol, **info})
        return info

    # ── kill criterion (sleeve drawdown, per variant; the BENCH control is never halted) ─────
    def _check_kill(self) -> dict:
        from backend.database.models import TrendD1State

        res: dict[str, Any] = {}
        with self._sf() as s:
            for v in self.cfg.variants:
                d = portfolio_drawdown(s, v)
                breached = v != "BENCH" and d is not None and d > self.cfg.kill_dd
                res[v] = {"drawdown": d, "kill_breached": bool(breached)}
                if breached:
                    logger.warning("TREND_D1 KILL CRITERION [%s]: sleeve drawdown %.2f%% > %.2f%% (enforce=%s)", v, d * 100, self.cfg.kill_dd * 100, self.cfg.kill_enforce)
                    if self.cfg.kill_enforce:
                        for st in s.query(TrendD1State).filter(TrendD1State.variant == v).all():
                            st.halted = True
                        s.commit()
        return {"kill": res}


# ═══════════════════════════════════════════════════════════════════════════
# Reporting (90-day review)
# ═══════════════════════════════════════════════════════════════════════════
def _daily_frame(session: Any, variant: str) -> pd.DataFrame:
    from backend.database.models import TrendD1Daily

    rows = session.query(TrendD1Daily).filter(TrendD1Daily.variant == variant).order_by(TrendD1Daily.date, TrendD1Daily.symbol).all()
    return pd.DataFrame([
        {
            "symbol": r.symbol, "date": r.date, "close": r.close, "equity": r.equity, "paper_ret": r.paper_ret,
            "replay_ret": r.replay_ret, "delta_bp": r.delta_bp, "fees": r.fees, "funding_paid": r.funding_paid,
            "replay_funding_assumed": r.replay_funding_assumed, "weight": r.target_weight, "replay_weight": r.replay_weight,
        }
        for r in rows
    ])


def portfolio_series(session: Any, variant: str = "A") -> Optional[pd.DataFrame]:
    """Equal-weight sleeve of one variant: summed equity, paper return, mean backtest-replay return, by date."""
    from backend.database.models import TrendD1State

    d = _daily_frame(session, variant)
    if d.empty:
        return None
    states = session.query(TrendD1State).filter(TrendD1State.variant == variant).all()
    eq = d.pivot(index="date", columns="symbol", values="equity").sort_index().ffill()
    # Flow-neutral sleeve return. Symbols can join the sleeve later (6 symbols
    # were added on 2026-12-28), and their starting capital is an inflow, not a
    # gain. Each symbol base is its previous marked equity, or its own
    # start_equity on its first marked day. The old code divided the first day
    # by the CURRENT sum of all start equities (17,500 vs 10,000 then), which
    # produced a fake ~42.9% drawdown.
    starts = {st.symbol: float(st.start_equity or 0.0) for st in states}
    base = eq.shift(1)
    for col in eq.columns:
        first = eq[col].first_valid_index()
        if first is None:
            continue
        start_eq = starts.get(col) or 0.0
        base.loc[first, col] = start_eq if start_eq > 0 else float(eq.loc[first, col])
    base = base.where(eq.notna())
    total = eq.sum(axis=1)
    base_total = base.sum(axis=1)
    paper = (total / base_total.where(base_total > 0) - 1.0).fillna(0.0)
    replay_ret = d.pivot(index="date", columns="symbol", values="replay_ret").sort_index().mean(axis=1, skipna=True)
    out = pd.DataFrame({"equity": total, "paper_ret": paper, "replay_ret": replay_ret})
    out["delta_bp"] = (out["paper_ret"] - out["replay_ret"]) * 1e4
    return out


def _max_dd(rets: pd.Series) -> Optional[float]:
    rets = rets.dropna()
    if rets.empty:
        return None
    eq = (1 + rets).cumprod()
    peak = np.maximum.accumulate(np.concatenate([[1.0], eq.values]))[1:]
    return float((1 - eq.values / peak).max())


def portfolio_drawdown(session: Any, variant: str = "A") -> Optional[float]:
    ps = portfolio_series(session, variant)
    return None if ps is None else _max_dd(ps["paper_ret"])


def _summarize_variant(session: Any, cfg: TrendD1Config, variant: str) -> dict:
    from backend.database.models import TrendD1Fill, TrendD1State

    states = session.query(TrendD1State).filter(TrendD1State.variant == variant).order_by(TrendD1State.symbol).all()
    ps = portfolio_series(session, variant)
    d = _daily_frame(session, variant)
    fills = session.query(TrendD1Fill).filter(TrendD1Fill.variant == variant).order_by(TrendD1Fill.ts).all()
    exits = [f for f in fills if f.action == "EXIT" and f.trip_pnl is not None]
    wins = sum(f.trip_pnl for f in exits if f.trip_pnl > 0)
    losses = -sum(f.trip_pnl for f in exits if f.trip_pnl < 0)

    out: dict[str, Any] = {
        "variant": variant,
        "description": VARIANTS[variant].description,
        "states": [
            {"symbol": st.symbol, "equity": float(st.last_equity or 0.0), "units": float(st.units), "target_weight": float(st.target_weight),
             "started": st.started_date, "last_marked": st.last_marked_date, "last_decision": st.last_decision_date, "halted": bool(st.halted),
             "bt_p5_90d": st.bt_p5_90d}
            for st in states
        ],
        "days_tracked": 0,
        "review_ready": False,
        "trades": {
            "fills": len(fills), "closed_round_trips": len(exits),
            "wins": sum(1 for f in exits if f.trip_pnl > 0),
            "profit_factor": (wins / losses) if losses > 0 else None,
            "net_trip_pnl_usd": float(sum(f.trip_pnl for f in exits)),
            "fees_usd": float(sum(f.fee for f in fills)),
            "open_round_trips": sum(1 for st in states if st.units > 1e-12),
        },
    }
    if ps is None or ps.empty:
        out["verdict"] = {"note": "no closed days marked yet"}
        return out

    n = int(len(ps))
    rep = ps["replay_ret"].dropna()
    paper_dd = _max_dd(ps["paper_ret"])
    med_abs = float(ps["delta_bp"].abs().median()) if ps["delta_bp"].notna().any() else None
    ret90 = float((1 + ps["paper_ret"].tail(REVIEW_DAYS)).prod() - 1)
    p5s = [st.bt_p5_90d for st in states if st.bt_p5_90d is not None]
    p5 = float(np.mean(p5s)) if p5s else None
    funding_real = float(d["funding_paid"].sum())
    eq_prev = d["equity"] / (1 + d["paper_ret"])
    funding_assumed = float((d["replay_funding_assumed"].fillna(0.0) * eq_prev).sum())

    per_symbol = {}
    for sym, g in d.groupby("symbol"):
        per_symbol[sym] = {
            "days": int(len(g)),
            "median_abs_delta_bp": _clean(g["delta_bp"].abs().median()),
            "mean_delta_bp": _clean(g["delta_bp"].mean()),
            "paper_cum_ret": _clean((1 + g["paper_ret"]).prod() - 1),
            "replay_cum_ret": _clean((1 + g["replay_ret"].dropna()).prod() - 1) if g["replay_ret"].notna().any() else None,
        }
    out.update({
        "days_tracked": n,
        "first_day": ps.index[0], "last_day": ps.index[-1],
        "paper_cum_ret": float((1 + ps["paper_ret"]).prod() - 1),
        "replay_cum_ret": float((1 + rep).prod() - 1) if len(rep) else None,
        "paper_max_dd": paper_dd,
        "paper_equity_usd": float(ps["equity"].iloc[-1]),
        "paper_sharpe": _clean(ps["paper_ret"].mean() / ps["paper_ret"].std() * math.sqrt(365)) if n >= 30 and ps["paper_ret"].std() > 0 else None,
        "tracking": {
            "median_abs_delta_bp": med_abs, "mean_delta_bp": _clean(ps["delta_bp"].mean()), "p95_abs_delta_bp": _clean(ps["delta_bp"].abs().quantile(0.95)),
            "tolerance_bp": TRACKING_TOL_BP, "per_symbol": per_symbol,
        },
        "funding": {"real_paid_usd": funding_real, "backtest_assumed_usd": funding_assumed, "real_minus_assumed_usd": funding_real - funding_assumed},
        "last_90d_paper_ret": ret90, "backtest_p5_90d": p5,
        "review_ready": n >= REVIEW_DAYS,
    })
    flags = {
        "tracking_ok": None if (med_abs is None or n < MIN_DAYS_FOR_TRACKING_VERDICT) else bool(med_abs < TRACKING_TOL_BP),
        "dd_kill_breached": bool(variant != "BENCH" and paper_dd is not None and paper_dd > cfg.kill_dd),
        "below_backtest_p5_90d": None if (p5 is None or n < REVIEW_DAYS) else bool(ret90 < p5),
    }
    out["verdict"] = {
        "flags": flags,
        "kill": bool(flags["dd_kill_breached"] or flags["below_backtest_p5_90d"] or flags["tracking_ok"] is False),
        "note": "tracking_ok=False means an implementation bug (kill criterion); judged on fidelity, not on t-stats.",
    }
    return out


def summarize(session: Any, cfg: Optional[TrendD1Config] = None) -> dict:
    """Everything the 90-day review needs, from the DB only (no network)."""
    cfg = cfg or TrendD1Config()
    blocks = {v: _summarize_variant(session, cfg, v) for v in cfg.variants}
    out: dict[str, Any] = {
        "strategy": STRATEGY_TAG,
        "paper_only": True,
        "config": {
            "variants": list(cfg.variants), "symbols": list(cfg.symbols), "target_vol": cfg.target_vol, "max_lev": cfg.max_lev,
            "band": cfg.band, "fee_rate": cfg.fee_rate, "slippage": cfg.slippage, "bt_fund_ann": cfg.bt_fund_ann,
            "kill_dd": cfg.kill_dd, "kill_enforce": cfg.kill_enforce, "oos_start": cfg.oos_start,
        },
        "backtest_reference": {
            "A_oos_2024_to_oct_2026": "Sharpe ~0.4, PF/trade 1.8-2.1, max DD 9-11% @10% vol target, ~15 trades/asset/yr, t<1 (risk-managed beta, not proven alpha)",
            "Z9_independent_replication_apr2025_oct2026": "BTC Sharpe ~0.05 (flat) but sidestepped a ~53% BTC drop; vol-scaled always-long full-history Sharpe 1.11",
        },
        "variants": blocks,
    }
    bench = blocks.get("BENCH")
    if bench and bench.get("days_tracked"):
        cmp_ = {}
        for v, b in blocks.items():
            if v == "BENCH" or not b.get("days_tracked"):
                continue
            cmp_[v] = {
                "cum_ret_minus_bench": b["paper_cum_ret"] - bench["paper_cum_ret"],
                "max_dd_minus_bench": (b["paper_max_dd"] or 0.0) - (bench["paper_max_dd"] or 0.0),
                "lower_dd_than_bench": bool((b["paper_max_dd"] or 0.0) < (bench["paper_max_dd"] or 0.0)),
            }
        out["vs_bench_paper"] = cmp_
    return _jsonable(out)


def _jsonable(o: Any) -> Any:
    if isinstance(o, dict):
        return {str(k): _jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_jsonable(v) for v in o]
    if isinstance(o, (pd.Timestamp, datetime)):
        return str(o)
    return _clean(o)

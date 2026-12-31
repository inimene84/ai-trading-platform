"""
Shadow PnL Tracker — score the trades the gates refused
========================================================
Every cycle the decision pipeline persists a `TradingSignal` row for EVERY
evaluation — including the ones that were vetoed or blocked (Kronos veto,
RANGING block, funding gate, min-edge gate, expectancy gate, LLM risk
reviewer, correlation caps, ...). Today those rows are write-only: nobody
knows whether a gate is *saving* money (blocking losers) or *costing* money
(blocking winners).

This tracker closes that loop. For each non-executed directional signal it
reconstructs the hypothetical trade (entry = first bar close at/after the
signal; SL/TP from the signal row when present, else ATR defaults) and walks
forward 1h bars until SL/TP is touched or a horizon (default 48 bars) is
reached. The outcome is stored in `shadow_outcomes` and aggregated per gate:

    avg_shadow_r > 0  → the gate blocked net winners  → COSTING money
    avg_shadow_r < 0  → the gate blocked net losers   → SAVING money

Design:
  • Pure scoring function (`score_hypothetical`) — unit-testable, no I/O.
  • Bars are supplied by an injected fetcher so the module never imports
    broker clients directly (testable offline, reusable for cTrader/Binance).
  • Idempotent: a signal is scored at most once (unique signal_id).
  • Never raises into callers — the trading loop must not break because of
    analytics.

CLI: scripts/run_shadow_tracker.py
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

# ── Tunables ────────────────────────────────────────────────────────────────
HORIZON_BARS = 48          # score at most 48 x 1h bars forward (~2 days)
SIGNAL_LOOKBACK_HOURS = 96 # only score signals from the last 4 days
SL_ATR_MULT = 1.0          # reconstruction defaults == RiskConfig defaults
TP_ATR_MULT = 2.5
ATR_PERIOD = 14

# Signal statuses that mean "the gate said no" (executed = real trade, skip)
BLOCKED_STATUSES = {"rejected", "skipped", "evaluated"}


def is_crypto_symbol(symbol: str) -> bool:
    """Binance perp-style quotes only.

    startswith('BTC'/'ETH'/'SOL') would send cTrader BTCUSD/ETHUSD to Binance.
    """
    return (symbol or "").upper().endswith(("USDT", "USDC", "BUSD"))


_CTRADER_CRYPTO_TO_BINANCE: Dict[str, str] = {
    "BTCUSD": "BTCUSDT",
    "ETHUSD": "ETHUSDT",
    "SOLUSD": "SOLUSDT",
    "XRPUSD": "XRPUSDT",
    "ADAUSD": "ADAUSDT",
    "BNBUSD": "BNBUSDT",
    "DOGUSD": "DOGEUSDT",
    "DOGEUSD": "DOGEUSDT",
    "DOTUSD": "DOTUSDT",
    "AVXUSD": "AVAXUSDT",
    "AVAXUSD": "AVAXUSDT",
    "LNKUSD": "LINKUSDT",
    "LINKUSD": "LINKUSDT",
}


def canonical_shadow_symbol(symbol: str) -> str:
    """Collapse BTCUSD / BTCUSDT / BTCUSDC (and ETH/SOL...) to one instrument key."""
    sym = (symbol or "").strip().upper()
    for quote in ("USDT", "USDC", "BUSD"):
        if sym.endswith(quote) and len(sym) > len(quote):
            base = sym[: -len(quote)]
            if base == "DOGE":
                return "DOGUSD"
            if base == "AVAX":
                return "AVXUSD"
            if base == "LINK":
                return "LNKUSD"
            return f"{base}USD"
    if sym == "DOGEUSD":
        return "DOGUSD"
    if sym == "AVAXUSD":
        return "AVXUSD"
    if sym == "LINKUSD":
        return "LNKUSD"
    return sym


def binance_klines_symbol_for_shadow(symbol: str) -> Optional[str]:
    """Return a real Binance 1h klines symbol for crypto signals when offline."""
    sym = (symbol or "").strip().upper()
    if is_crypto_symbol(sym):
        return sym
    return _CTRADER_CRYPTO_TO_BINANCE.get(sym)


MAX_SHADOW_ENTRY_DRIFT = 0.15
SHADOW_DEDUP_WINDOW_SEC = 3600


# Needles match reasons actually written by decision_engine / trading_loop /
# kronos_gate on THIS branch (see _record_eval and signal_reason concatenations).
# Order matters: more specific strings first so e.g. "below threshold ... in
# RANGING regime" is confidence_gate, not ranging_block; the early ranging
# reason mentions "Kronos/LLM cost" so ranging must beat the Kronos needle;
# and "vetoed by risk reviewer" must not be swallowed by a Kronos match.
_GATE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("shadow_strategy", ("shadow_strategy", "shadow_only")),
    ("llm_risk_reviewer", ("vetoed by risk reviewer", "risk reviewer")),
    ("confidence_gate", ("confidence below threshold", "below threshold")),
    ("ranging_block", ("ranging regime", "ranging:")),
    ("kronos_veto", (
        "preexecutiongate", "shadow_vetoed", "kronos",
        "heuristic timing", "vision llm",
    )),
    ("min_edge_gate", ("min-edge", "min edge", "min_edge")),
    ("funding_gate", ("funding rate", "blocked by funding")),
    ("expectancy_gate", ("expectancy",)),
    ("correlation_cap", (
        "same-direction", "same direction", "correlated", "direction notional",
    )),
    ("exposure_cap", ("exposure cap", "notional cap")),
    ("max_positions", ("max positions",)),
    ("symbol_quality_gate", ("blacklist", "illiquid", "quote volume")),
    ("ai_opinion_gate", ("ai opinion too weak",)),
    ("cooldown", ("cooldown",)),
    ("margin_gate", ("insufficient margin", "entries blocked", "kill switch")),
    ("duplicate_block", ("already have", "position already open", "duplicate blocked")),
)


# ── Gate classification ─────────────────────────────────────────────────────
def classify_gate(reasoning: str, status: str = "") -> str:
    """Map a signal's reasoning text to the gate that blocked it."""
    r = (reasoning or "").lower()
    for gate, needles in _GATE_RULES:
        if any(n in r for n in needles):
            return gate
    if (status or "").lower() == "skipped":
        return "order_failed"
    return "other"


# ── ATR (matches decision_engine.atr_from_bars semantics) ───────────────────
def atr_from_bars(bars: List[Dict[str, Any]], fallback_price: float, periods: int = ATR_PERIOD) -> float:
    if not bars:
        return fallback_price * 0.02
    window = bars[-(periods + 1):] if len(bars) >= periods + 1 else bars
    if len(window) < 2:
        return fallback_price * 0.02
    trs = []
    for i in range(1, len(window)):
        h, l_val, prev_c = window[i]["high"], window[i]["low"], window[i - 1]["close"]
        trs.append(max(h - l_val, abs(h - prev_c), abs(l_val - prev_c)))
    return sum(trs) / len(trs) if trs else fallback_price * 0.02


# ── Bar timestamp parsing (tolerant: iso date / ms epoch / s epoch) ─────────
def bar_ts(bar: Dict[str, Any]) -> Optional[float]:
    v = bar.get("date") or bar.get("time") or bar.get("open_time")
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return v / 1000.0 if v > 1e12 else float(v)
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


# ── Pure scoring ────────────────────────────────────────────────────────────
@dataclass
class ShadowScore:
    exit_price: float
    exit_reason: str          # "sl" | "tp" | "timeout"
    pnl_pct: float            # signed % move captured, direction-aware
    pnl_r: float              # PnL in R multiples (risk = entry→SL distance)
    mfe_r: float              # max favorable excursion (R)
    mae_r: float              # max adverse excursion (R, negative)
    bars_elapsed: int


def score_hypothetical(
    direction: str,
    entry: float,
    sl: float,
    tp: float,
    bars_after: List[Dict[str, Any]],
    horizon: int = HORIZON_BARS,
) -> Optional[ShadowScore]:
    """Walk bars forward and resolve the hypothetical trade.

    Conservative same-bar rule: if a bar touches BOTH SL and TP we assume the
    stop was hit first (never credit the optimistic path).
    """
    if not bars_after or entry <= 0 or sl <= 0 or tp <= 0 or sl == entry:
        return None
    risk = abs(entry - sl)
    sign = 1.0 if direction == "BUY" else -1.0

    mfe = 0.0
    mae = 0.0
    is_buy = direction == "BUY"
    for i, bar in enumerate(bars_after[:horizon], start=1):
        high, low = bar["high"], bar["low"]
        # Direction-aware excursion: shorts move favorably on the low, not the high.
        if is_buy:
            mfe = max(mfe, (high - entry) / risk)
            mae = min(mae, (low - entry) / risk)
            sl_hit = low <= sl
            tp_hit = high >= tp
        else:
            mfe = max(mfe, (entry - low) / risk)
            mae = min(mae, (entry - high) / risk)
            sl_hit = high >= sl
            tp_hit = low <= tp

        if sl_hit:  # checked first on purpose (conservative)
            return ShadowScore(sl, "sl", sign * (sl - entry) / entry * 100,
                               sign * (sl - entry) / risk, mfe, mae, i)
        if tp_hit:
            return ShadowScore(tp, "tp", sign * (tp - entry) / entry * 100,
                               sign * (tp - entry) / risk, mfe, mae, i)

    last = bars_after[min(horizon, len(bars_after)) - 1]["close"]
    n = min(horizon, len(bars_after))
    return ShadowScore(last, "timeout", sign * (last - entry) / entry * 100,
                       sign * (last - entry) / risk, mfe, mae, n)


def reconstruct_levels(
    direction: str, entry: float, bars_before: List[Dict[str, Any]],
) -> tuple[float, float]:
    """ATR-based SL/TP for signals that were blocked before levels existed."""
    atr = atr_from_bars(bars_before, entry)
    if direction == "BUY":
        return entry - atr * SL_ATR_MULT, entry + atr * TP_ATR_MULT
    return entry + atr * SL_ATR_MULT, entry - atr * TP_ATR_MULT


# ── DB row (created lazily to avoid importing models at module import time) ─
def ensure_shadow_table():
    """Create the shadow_outcomes table if it doesn't exist."""
    from backend.database.connection import engine, Base
    from backend.database.models import ShadowOutcome  # noqa: F401
    Base.metadata.create_all(bind=engine, tables=[ShadowOutcome.__table__])


# ── Main update pass ────────────────────────────────────────────────────────
async def run_shadow_update(
    bars_fetcher: Callable[[str], Any],
    lookback_hours: int = SIGNAL_LOOKBACK_HOURS,
    horizon: int = HORIZON_BARS,
    dedupe_window_sec: int = SHADOW_DEDUP_WINDOW_SEC,
) -> Dict[str, int]:
    """Score all unscored blocked signals within the lookback window.

    `bars_fetcher(symbol)` must return a list of 1h bars (oldest→newest),
    each with high/low/close and a timestamp usable by `bar_ts`.
    Returns counters for logging.
    """
    from backend.database.connection import SessionLocal
    from backend.database.models import TradingSignal, ShadowOutcome

    stats = {"candidates": 0, "scored": 0, "unresolved": 0, "errors": 0, "deduped": 0}
    cutoff = datetime.now(timezone.utc) - timedelta(hours=lookback_hours)

    db = SessionLocal()
    try:
        all_rows = (
            db.query(TradingSignal)
            .filter(
                TradingSignal.timestamp >= cutoff,
                TradingSignal.direction.in_(["BUY", "SELL"]),
                TradingSignal.status.in_(list(BLOCKED_STATUSES)),
            )
            .order_by(TradingSignal.timestamp.asc())
            .all()
        )
        already = {
            sid for (sid,) in db.query(ShadowOutcome.signal_id).all()
        }
        # Seed shadow_strategy dedup state from already-scored rows in the window
        last_seen_epoch: Dict[tuple[str, str, str], float] = {}
        if dedupe_window_sec > 0:
            for r in all_rows:
                if r.id in already and classify_gate(r.reasoning, r.status) == "shadow_strategy":
                    rts = r.timestamp if r.timestamp.tzinfo else r.timestamp.replace(tzinfo=timezone.utc)
                    dkey = (
                        canonical_shadow_symbol(r.symbol),
                        str(r.strategy or "").upper(),
                        str(r.direction or "").upper(),
                    )
                    last_seen_epoch[dkey] = max(last_seen_epoch.get(dkey, 0.0), rts.timestamp())
        rows = [r for r in all_rows if r.id not in already]
        stats["candidates"] = len(rows)
    finally:
        db.close()

    bars_cache: Dict[str, List[Dict[str, Any]]] = {}
    for sig in rows:
        try:
            gate_name = classify_gate(sig.reasoning, sig.status)
            sig_ts = sig.timestamp
            if sig_ts.tzinfo is None:
                sig_ts = sig_ts.replace(tzinfo=timezone.utc)
            sig_epoch = sig_ts.timestamp()

            if dedupe_window_sec > 0 and gate_name == "shadow_strategy":
                dkey = (
                    canonical_shadow_symbol(sig.symbol),
                    str(sig.strategy or "").upper(),
                    str(sig.direction or "").upper(),
                )
                prev_ep = last_seen_epoch.get(dkey)
                if prev_ep is not None and (sig_epoch - prev_ep) < dedupe_window_sec:
                    stats["deduped"] += 1
                    continue
                last_seen_epoch[dkey] = sig_epoch

            sym = sig.symbol
            if sym not in bars_cache:
                raw_bars = await bars_fetcher(sym) or []
                bars_cache[sym] = [
                    b for b in raw_bars
                    if isinstance(b, dict) and not b.get("synthetic")
                ]
            bars = bars_cache[sym]
            if len(bars) < 5:
                stats["errors"] += 1
                continue

            idx = next(
                (i for i, b in enumerate(bars) if (bar_ts(b) or 0) >= sig_epoch),
                None,
            )
            if idx is None:
                stats["unresolved"] += 1  # signal newer than our newest bar
                continue

            bars_before = bars[: idx + 1]
            bars_after = bars[idx + 1:]
            bar_close = float(bars[idx]["close"])
            if sig.entry_price and float(sig.entry_price) > 0 and bar_close > 0:
                sig_entry = float(sig.entry_price)
                if abs(bar_close - sig_entry) / sig_entry > MAX_SHADOW_ENTRY_DRIFT:
                    logger.warning(
                        "shadow skip %s #%s: bar close %s deviates >15%% from signal entry %s",
                        sym, sig.id, bar_close, sig_entry,
                    )
                    stats["errors"] += 1
                    continue
            entry = float(sig.entry_price or bar_close)
            if sig.stop_loss and sig.take_profit:
                sl, tp = float(sig.stop_loss), float(sig.take_profit)
            else:
                sl, tp = reconstruct_levels(sig.direction, entry, bars_before)

            if len(bars_after) < 1:
                stats["unresolved"] += 1
                continue
            resolved = any(
                (b["low"] <= sl if sig.direction == "BUY" else b["high"] >= sl) or
                (b["high"] >= tp if sig.direction == "BUY" else b["low"] <= tp)
                for b in bars_after[:horizon]
            )
            if not resolved and len(bars_after) < horizon:
                stats["unresolved"] += 1  # window still open — score next run
                continue

            score = score_hypothetical(sig.direction, entry, sl, tp, bars_after, horizon)
            if not score:
                stats["errors"] += 1
                continue

            db = SessionLocal()
            try:
                db.add(ShadowOutcome(
                    signal_id=sig.id,
                    symbol=sym,
                    direction=sig.direction,
                    gate=gate_name,
                    signal_time=sig_ts,
                    confidence=float(sig.confidence or 0.0),
                    entry_price=entry,
                    stop_loss=sl,
                    take_profit=tp,
                    exit_price=score.exit_price,
                    exit_reason=score.exit_reason,
                    pnl_pct=round(score.pnl_pct, 4),
                    pnl_r=round(score.pnl_r, 4),
                    mfe_r=round(score.mfe_r, 4),
                    mae_r=round(score.mae_r, 4),
                    bars_elapsed=score.bars_elapsed,
                ))
                db.commit()
                stats["scored"] += 1
            except Exception as e:
                db.rollback()
                logger.warning(f"shadow persist failed for signal {sig.id}: {e}")
                stats["errors"] += 1
            finally:
                db.close()
        except Exception as e:
            logger.warning(f"shadow scoring failed for signal {getattr(sig, 'id', '?')}: {e}")
            stats["errors"] += 1

    return stats


# ── Aggregation report ──────────────────────────────────────────────────────
def shadow_report(days: int = 30) -> List[Dict[str, Any]]:
    """Per-gate aggregate: is each gate saving or costing money?

    avg_shadow_r > 0 → blocked trades would have WON  → gate is COSTING
    avg_shadow_r < 0 → blocked trades would have LOST → gate is SAVING
    """
    from sqlalchemy import func, cast, Integer
    from backend.database.connection import SessionLocal
    from backend.database.models import ShadowOutcome

    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    db = SessionLocal()
    try:
        rows = (
            db.query(
                ShadowOutcome.gate,
                func.count(ShadowOutcome.id),
                func.avg(ShadowOutcome.pnl_r),
                func.avg(ShadowOutcome.pnl_pct),
                func.avg(ShadowOutcome.mfe_r),
                func.sum(cast(ShadowOutcome.pnl_r > 0, Integer)),
            )
            .filter(ShadowOutcome.signal_time >= cutoff)
            .group_by(ShadowOutcome.gate)
            .all()
        )
    finally:
        db.close()

    report = []
    for gate, n, avg_r, avg_pct, avg_mfe, wins in rows:
        win_rate = (wins or 0) / n if n else 0.0
        verdict = "COSTING" if (avg_r or 0) > 0.05 else "SAVING" if (avg_r or 0) < -0.05 else "NEUTRAL"
        report.append({
            "gate": gate,
            "blocked_signals": n,
            "win_rate_if_taken": round(win_rate, 3),
            "avg_shadow_r": round(float(avg_r or 0), 3),
            "avg_shadow_pnl_pct": round(float(avg_pct or 0), 3),
            "avg_mfe_r": round(float(avg_mfe or 0), 3),
            "verdict": verdict,
        })
    return sorted(report, key=lambda r: r["avg_shadow_r"], reverse=True)


def shadow_report_by_strategy(days: int = 30) -> List[Dict[str, Any]]:
    """Per-(strategy, direction) aggregate for shadow_strategy outcomes."""
    from sqlalchemy import func, cast, Integer
    from backend.database.connection import SessionLocal
    from backend.database.models import ShadowOutcome, TradingSignal

    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    db = SessionLocal()
    try:
        rows = (
            db.query(
                TradingSignal.strategy,
                ShadowOutcome.direction,
                func.count(ShadowOutcome.id),
                func.avg(ShadowOutcome.pnl_r),
                func.avg(ShadowOutcome.pnl_pct),
                func.avg(ShadowOutcome.mfe_r),
                func.sum(cast(ShadowOutcome.pnl_r > 0, Integer)),
            )
            .join(TradingSignal, TradingSignal.id == ShadowOutcome.signal_id)
            .filter(
                ShadowOutcome.signal_time >= cutoff,
                ShadowOutcome.gate == "shadow_strategy",
            )
            .group_by(TradingSignal.strategy, ShadowOutcome.direction)
            .all()
        )
    finally:
        db.close()

    out = []
    for strat, direction, n, avg_r, avg_pct, avg_mfe, wins in rows:
        win_rate = (wins or 0) / n if n else 0.0
        out.append({
            "strategy": strat or "unknown",
            "direction": direction or "",
            "n": n,
            "win_rate": round(win_rate, 3),
            "avg_shadow_r": round(float(avg_r or 0.0), 3),
            "avg_shadow_pnl_pct": round(float(avg_pct or 0.0), 3),
            "avg_mfe_r": round(float(avg_mfe or 0.0), 3),
        })
    return sorted(out, key=lambda r: r["avg_shadow_r"], reverse=True)

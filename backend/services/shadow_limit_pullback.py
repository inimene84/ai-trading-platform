"""Shadow-only limit-pullback entry logger (phase a).

When an entry signal is approved for DONCHIAN_H1_BREAKOUT, SLINGSHOT_PULLBACK_REENTRY
or the Binance "combined" strategy, this module records a *shadow* limit order in
shadow_strategy_trades (rows tagged source='shadow_limit_pullback'):

  * limit = signal price -/+ offset * ATR(1h)  (BUY below, SELL above)
  * valid for TTL hours (default 24h); filled when a bar touches the limit,
    otherwise expired
  * after the fill, exits are simulated with the same SL/TP distances (relative to
    the fill price, as in the 2027-01-01 backtest) and the same exit-manager rules
    the venue uses now (cTrader BE/trail in R; Binance partial TP + ATR trail)
  * comparison legs: market entry at the signal price (actual trade outcome when
    the trade was executed and is closed) and an always-short baseline

Guarantees:
  * Never places real or paper orders and never calls any broker order method.
  * Never changes live entry logic, the exit manager, or existing shadow rows
    (the existing resolver only reads status='open'; these rows use lp_* statuses).
  * Every public entry point swallows its own errors.
  * Off unless SHADOW_LIMIT_PULLBACK_ENABLED is truthy.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import text

logger = logging.getLogger(__name__)

SOURCE = "shadow_limit_pullback"
DEFAULT_STRATEGIES = "DONCHIAN_H1_BREAKOUT,SLINGSHOT_PULLBACK_REENTRY,combined"

ST_PENDING = "lp_pending"
ST_OPEN = "lp_open"          # filled, exit simulation still running
ST_CLOSED = "lp_closed"      # filled and exit simulated
ST_EXPIRED = "lp_expired"    # never filled within TTL

_COLUMNS: Tuple[Tuple[str, str], ...] = (
    ("lp_status", "TEXT"),            # pending | filled | expired
    ("lp_signal_price", "REAL"),
    ("lp_limit_price", "REAL"),
    ("lp_offset_atr", "REAL"),
    ("lp_ttl_hours", "REAL"),
    ("lp_expires_at", "DATETIME"),
    ("lp_atr_15m", "REAL"),
    ("lp_atr_1h", "REAL"),
    ("lp_atr_basis", "TEXT"),
    ("lp_sl_dist", "REAL"),
    ("lp_tp_dist", "REAL"),
    ("lp_fill_time", "DATETIME"),
    ("lp_fill_price", "REAL"),
    ("lp_exit_model", "TEXT"),
    ("lp_market_r", "REAL"),
    ("lp_market_source", "TEXT"),     # actual | simulated | pending
    ("lp_market_trade_id", "INTEGER"),
    ("lp_market_exit_reason", "TEXT"),
    ("lp_short_r", "REAL"),
    ("lp_short_exit_reason", "TEXT"),
    ("lp_diff_vs_market_r", "REAL"),
    ("lp_diff_vs_short_r", "REAL"),
)

_schema_done = False
_TASKS: set = set()


def _truthy(v: Optional[str]) -> bool:
    return str(v or "").strip().lower() in {"1", "true", "yes", "on"}


def enabled() -> bool:
    return _truthy(os.getenv("SHADOW_LIMIT_PULLBACK_ENABLED", "false"))


def _float_env(name: str, default: float) -> float:
    try:
        raw = os.getenv(name, "")
        return float(raw) if raw not in (None, "") else default
    except (TypeError, ValueError):
        return default


def _pos_env(name: str, default: float) -> float:
    v = _float_env(name, default)
    return v if v > 0 else default


def offset_atr() -> float:
    return _pos_env("SHADOW_LIMIT_PULLBACK_OFFSET_ATR", 0.25)


def ttl_hours() -> float:
    return _pos_env("SHADOW_LIMIT_PULLBACK_TTL_HOURS", 24.0)


def strategies() -> set:
    raw = os.getenv("SHADOW_LIMIT_PULLBACK_STRATEGIES", DEFAULT_STRATEGIES) or DEFAULT_STRATEGIES
    return {s.strip().upper() for s in raw.split(",") if s.strip()}


def strategy_allowed(strategy: str) -> bool:
    return (strategy or "").strip().upper() in strategies()


def _engine(bind=None):
    if bind is not None:
        return bind
    from backend.database.connection import engine
    return engine


def ensure_schema(bind=None) -> None:
    """Create shadow_strategy_trades if missing and add lp_* columns (additive only)."""
    global _schema_done
    from backend.services.shadow_strategy_tracker import ensure_shadow_strategy_schema

    eng = _engine(bind)
    ensure_shadow_strategy_schema(eng)
    with eng.begin() as conn:
        existing = {row[1] for row in conn.execute(text("PRAGMA table_info(shadow_strategy_trades)"))}
        for col, typ in _COLUMNS:
            if col not in existing:
                conn.execute(text(f"ALTER TABLE shadow_strategy_trades ADD COLUMN {col} {typ}"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_sst_source ON shadow_strategy_trades (source)"))
    _schema_done = True


def _session_factory(session_factory=None):
    if session_factory is not None:
        return session_factory
    from backend.database.connection import SessionLocal
    return SessionLocal


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _fmt(dt: Optional[datetime]) -> Optional[str]:
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else None


def _epoch_to_naive(ep: float) -> datetime:
    return datetime.fromtimestamp(ep, tz=timezone.utc).replace(tzinfo=None)


def _norm_dir(direction: str) -> str:
    d = (direction or "").strip().upper()
    if d == "LONG":
        return "BUY"
    if d == "SHORT":
        return "SELL"
    return d


def atr_from_bars(bars: List[Dict[str, Any]], periods: int = 14) -> Optional[float]:
    """Simple-mean true range ATR over the last `periods` bars."""
    if not bars or len(bars) < 2:
        return None
    window = bars[-(periods + 1):]
    trs = []
    for i in range(1, len(window)):
        h = float(window[i]["high"])
        low = float(window[i]["low"])
        pc = float(window[i - 1]["close"])
        trs.append(max(h - low, abs(h - pc), abs(low - pc)))
    if not trs:
        return None
    v = sum(trs) / len(trs)
    return v if v > 0 else None


def limit_price_for(direction: str, signal_price: float, atr: float, offset: float) -> float:
    side = 1.0 if _norm_dir(direction) == "BUY" else -1.0
    return float(signal_price) - side * float(offset) * float(atr)


def _bar_seconds(tf: str) -> int:
    return {"5m": 300, "15m": 900, "1h": 3600}.get(tf, 900)


def _bars_symbol(symbol: str) -> str:
    """Binance klines symbol for the price path (gold XAUUSD -> PAXGUSDT proxy)."""
    from backend.services.shadow_tracker import binance_klines_symbol_for_shadow

    sym = (symbol or "").strip().upper()
    if sym in {"XAUUSD", "XAUUSDT", "GOLD"}:
        return "PAXGUSDT"
    mapped = binance_klines_symbol_for_shadow(sym) or sym
    if mapped.endswith("USDC"):
        mapped = mapped[:-4] + "USDT"
    return mapped


async def fetch_bars(symbol: str, interval: str, limit: int = 1000) -> List[Dict[str, Any]]:
    """Public Binance klines (read-only market data), synthetic bars dropped."""
    from backend.services.binance_market_data import binance_market_data
    from backend.services.shadow_strategy_tracker import _filter_real_bars

    bars = await binance_market_data.get_klines(_bars_symbol(symbol), interval=interval, limit=limit)
    return _filter_real_bars(bars)


def _closed_before(bars: List[Dict[str, Any]], epoch: float, tf: str) -> List[Dict[str, Any]]:
    from backend.services.shadow_tracker import bar_ts

    step = _bar_seconds(tf)
    out = []
    for b in bars:
        ts = bar_ts(b)
        if ts is not None and ts + step <= epoch + 1:
            out.append(b)
    return out


def _hold_hours(strategy: str) -> float:
    s = (strategy or "").strip().upper()
    if s == "COMBINED":
        return _pos_env("SHADOW_LIMIT_PULLBACK_COMBINED_MAX_HOLD_HOURS", 72.0)
    try:
        from backend.services.shadow_strategy_tracker import max_hold_hours_for_strategy
        return float(max_hold_hours_for_strategy(s))
    except Exception:
        return 48.0


async def record_signal(
    *,
    symbol: str,
    strategy: str,
    direction: str,
    signal_price: Optional[float],
    stop_loss: Optional[float],
    take_profit: Optional[float],
    broker: Optional[str] = None,
    signal_time: Optional[datetime] = None,
    bar_ts: Optional[int] = None,
    trade_id: Optional[int] = None,
    approval: str = "",
    bars_15m: Optional[List[Dict[str, Any]]] = None,
    bars_1h: Optional[List[Dict[str, Any]]] = None,
    session_factory=None,
    bind=None,
) -> Optional[int]:
    """Insert one pending shadow limit order. Returns row id or None. Never raises."""
    try:
        if not enabled() or not strategy_allowed(strategy):
            return None
        d = _norm_dir(direction)
        if d not in ("BUY", "SELL") or not signal_price or float(signal_price) <= 0:
            return None
        px = float(signal_price)
        if not stop_loss or float(stop_loss) <= 0:
            return None
        sl_dist = abs(px - float(stop_loss))
        if sl_dist <= 0:
            return None
        tp_dist = abs(float(take_profit) - px) if take_profit and float(take_profit) > 0 else None

        from backend.services.shadow_strategy_tracker import (
            _dt_to_epoch,
            _to_utc_naive,
            infer_broker,
            make_dedupe_key,
        )
        from backend.services.shadow_tracker import canonical_shadow_symbol

        sig_dt = _to_utc_naive(signal_time) if signal_time else _utcnow_naive()
        sig_ep = _dt_to_epoch(sig_dt)

        if bars_15m is None:
            try:
                bars_15m = await fetch_bars(symbol, "15m", 200)
            except Exception as err:
                logger.debug("shadow limit: 15m bars failed for %s: %s", symbol, err)
                bars_15m = []
        if bars_1h is None:
            try:
                bars_1h = await fetch_bars(symbol, "1h", 200)
            except Exception as err:
                logger.debug("shadow limit: 1h bars failed for %s: %s", symbol, err)
                bars_1h = []
        atr_15m = atr_from_bars(_closed_before(bars_15m or [], sig_ep, "15m"))
        atr_1h = atr_from_bars(_closed_before(bars_1h or [], sig_ep, "1h"))
        basis = "1h"
        atr_ref = atr_1h
        if not atr_ref:
            atr_ref, basis = atr_15m, "15m"
        if not atr_ref:
            atr_ref, basis = sl_dist, "sl_distance"
        off = offset_atr()
        ttl = ttl_hours()
        lim = limit_price_for(d, px, atr_ref, off)

        brk = infer_broker(symbol, broker)
        dkey = "LP|" + make_dedupe_key(brk, symbol, strategy, d, sig_ep, bar_ts=bar_ts)
        exit_model = (
            "binance_partial_atr_trail"
            if (strategy or "").strip().lower() == "combined"
            else "ctrader_be_trail_r"
        )

        if not _schema_done:
            ensure_schema(bind)
        sf = _session_factory(session_factory)
        db = sf()
        try:
            res = db.execute(
                text(
                    """
                    INSERT OR IGNORE INTO shadow_strategy_trades (
                        dedupe_key, symbol, canonical_symbol, broker, strategy, direction,
                        signal_time, bar_ts, entry_price, stop_loss, take_profit, reason,
                        timeframe, max_hold_hours, status, source,
                        lp_status, lp_signal_price, lp_limit_price, lp_offset_atr, lp_ttl_hours,
                        lp_expires_at, lp_atr_15m, lp_atr_1h, lp_atr_basis, lp_sl_dist, lp_tp_dist,
                        lp_exit_model, lp_market_trade_id, lp_market_source
                    ) VALUES (
                        :dk, :symbol, :canon, :broker, :strategy, :direction,
                        :signal_time, :bar_ts, :entry_price, :stop_loss, :take_profit, :reason,
                        '15m', :hold, :status, :source,
                        'pending', :sig_px, :lim, :off, :ttl,
                        :expires, :atr15, :atr1h, :basis, :sl_dist, :tp_dist,
                        :exit_model, :trade_id, 'pending'
                    )
                    """
                ),
                {
                    "dk": dkey,
                    "symbol": (symbol or "").strip().upper(),
                    "canon": canonical_shadow_symbol(symbol),
                    "broker": brk,
                    "strategy": (strategy or "").strip(),
                    "direction": d,
                    "signal_time": _fmt(sig_dt),
                    "bar_ts": int(bar_ts) if bar_ts else None,
                    "entry_price": lim,
                    "stop_loss": float(stop_loss),
                    "take_profit": float(take_profit) if take_profit else None,
                    "reason": ("shadow limit pullback; approval=" + str(approval))[:500],
                    "hold": _hold_hours(strategy),
                    "status": ST_PENDING,
                    "source": SOURCE,
                    "sig_px": px,
                    "lim": lim,
                    "off": off,
                    "ttl": ttl,
                    "expires": _fmt(_epoch_to_naive(sig_ep + ttl * 3600.0)),
                    "atr15": atr_15m,
                    "atr1h": atr_1h,
                    "basis": basis,
                    "sl_dist": sl_dist,
                    "tp_dist": tp_dist,
                    "exit_model": exit_model,
                    "trade_id": trade_id,
                },
            )
            db.commit()
            if res.rowcount and res.rowcount > 0:
                rid = db.execute(
                    text("SELECT id FROM shadow_strategy_trades WHERE dedupe_key = :dk"), {"dk": dkey}
                ).scalar()
                logger.info(
                    "SHADOW_LIMIT_PULLBACK pending #%s %s %s %s signal=%.6f limit=%.6f "
                    "(offset %.2f*ATR %s, ttl %.0fh) approval=%s",
                    rid, symbol, strategy, d, px, lim, off, basis, ttl, approval,
                )
                return int(rid) if rid is not None else None
            return None
        finally:
            db.close()
    except Exception as err:
        logger.warning("shadow limit pullback record skipped for %s/%s: %s", symbol, strategy, err)
        return None


def schedule_record(**kwargs) -> None:
    """Fire-and-forget wrapper for live call sites. Never raises, never blocks."""
    try:
        if not enabled() or not strategy_allowed(str(kwargs.get("strategy") or "")):
            return
        loop = asyncio.get_running_loop()
        task = loop.create_task(record_signal(**kwargs))
        _TASKS.add(task)
        task.add_done_callback(_TASKS.discard)
    except Exception as err:
        logger.debug("shadow limit pullback schedule skipped: %s", err)


def _exit_params() -> Dict[str, float]:
    return {
        "be_trig": _float_env("CTRADER_BE_TRIGGER_R", 1.2),
        "be_lock": _float_env("CTRADER_BE_LOCK_R", 0.15),
        "tr_start": _float_env("CTRADER_TRAIL_START_R", 1.6),
        "tr_dist": _float_env("CTRADER_TRAIL_DIST_R", 0.75),
        "trail_on": 1.0 if _truthy(os.getenv("TRAILING_STOP_ENABLED", "true")) else 0.0,
        "trail_act_atr": _float_env("TRAIL_ACTIVATION_ATR", 2.0),
        "trail_atr_mult": _float_env("TRAIL_ATR_MULT", 0.8),
        "partial_on": 1.0 if _truthy(os.getenv("PARTIAL_TP_ENABLED", "true")) else 0.0,
        "partial_atr": _float_env("PARTIAL_TP_ATR_MULT", 1.4),
        "partial_pct": _float_env("PARTIAL_TP_CLOSE_PCT", 0.5),
        "cost_rate": 2.0 * (_float_env("TAKER_FEE_RATE", 0.0004) + _float_env("SLIPPAGE_RATE", 0.0002)),
        "ctrader_em_on": 1.0 if _truthy(os.getenv("CTRADER_EXIT_MANAGER_ENABLED", "true")) else 0.0,
    }


def simulate_exit(
    *,
    direction: str,
    entry: float,
    sl_dist: float,
    tp_dist: Optional[float],
    bars: List[Tuple[float, Dict[str, Any]]],
    exit_model: str,
    start_epoch: float,
    max_hold_hours: float,
    fill_bar_first: bool = False,
    now_epoch: Optional[float] = None,
    params: Optional[Dict[str, float]] = None,
    atr_series: Optional[List[Optional[float]]] = None,
) -> Dict[str, Any]:
    """Bar-by-bar exit simulation. bars are (open_ts, bar) after entry.

    Conservative: SL checked before TP; exit-manager moves decided on a bar apply
    from the next bar. On the fill bar only the SL can trigger (TP not counted),
    matching the backtest. status is 'closed' or 'open'.
    """
    p = params or _exit_params()
    side = 1.0 if _norm_dir(direction) == "BUY" else -1.0
    sl0 = entry - side * sl_dist
    sl = sl0
    tp = entry + side * tp_dist if tp_dist and tp_dist > 0 else None
    R = sl_dist
    deadline = start_epoch + max_hold_hours * 3600.0
    remaining = 1.0
    realized = 0.0
    partial_done = False
    hw = entry
    mfe = 0.0
    reasons: List[str] = []

    def finish(px: float, ts: float, reason: str) -> Dict[str, Any]:
        nonlocal realized, remaining
        realized += remaining * side * (px - entry) / R
        remaining = 0.0
        reasons.append(reason)
        return {
            "status": "closed",
            "exit_price": px,
            "exit_time": _epoch_to_naive(ts),
            "reason": "+".join(reasons),
            "r": round(realized, 4),
            "mfe_r": round(mfe, 4),
        }

    for idx, (ts, b) in enumerate(bars):
        o = float(b.get("open", b["close"]))
        h = float(b["high"])
        low = float(b["low"])
        c = float(b["close"])
        first = fill_bar_first and idx == 0

        hit_sl = (low <= sl) if side > 0 else (h >= sl)
        if hit_sl:
            px = sl
            if not first and ((side > 0 and o < sl) or (side < 0 and o > sl)):
                px = o
            return finish(px, ts, "SL_moved" if abs(sl - sl0) > 1e-12 else "SL")
        if tp is not None and not first:
            hit_tp = (h >= tp) if side > 0 else (low <= tp)
            if hit_tp:
                px = tp
                if (side > 0 and o > tp) or (side < 0 and o < tp):
                    px = o
                return finish(px, ts, "TP")
        if ts >= deadline:
            return finish(c, ts, "TIME")

        fav_ext = (h - entry) if side > 0 else (entry - low)
        mfe = max(mfe, fav_ext / R)

        if exit_model == "ctrader_be_trail_r":
            if p["ctrader_em_on"] and fav_ext >= p["be_trig"] * R:
                be = entry + side * p["be_lock"] * R
                target = be
                if fav_ext >= p["tr_start"] * R:
                    tl = (h - p["tr_dist"] * R) if side > 0 else (low + p["tr_dist"] * R)
                    target = max(be, tl) if side > 0 else min(be, tl)
                if (side > 0 and target > sl) or (side < 0 and target < sl):
                    sl = target
        else:
            atr = None
            if atr_series is not None and idx < len(atr_series):
                atr = atr_series[idx]
            if atr is None or atr <= 0:
                atr = c * 0.02
            if p["partial_on"] and not partial_done:
                lvl = entry + side * p["partial_atr"] * atr
                if (side > 0 and h >= lvl) or (side < 0 and low <= lvl):
                    frac = min(p["partial_pct"], remaining)
                    realized += frac * side * (lvl - entry) / R
                    remaining -= frac
                    partial_done = True
                    reasons.append("PARTIAL_TP")
                    be = entry + side * entry * p["cost_rate"]
                    if (side > 0 and be > sl) or (side < 0 and be < sl):
                        sl = be
                    if remaining <= 1e-9:
                        return {
                            "status": "closed", "exit_price": lvl,
                            "exit_time": _epoch_to_naive(ts), "reason": "+".join(reasons),
                            "r": round(realized, 4), "mfe_r": round(mfe, 4),
                        }
            if p["trail_on"]:
                hw = max(hw, c) if side > 0 else min(hw, c)
                act = p["trail_act_atr"] * atr
                dist = p["trail_atr_mult"] * atr
                armed = (hw - entry >= act) if side > 0 else (entry - hw >= act)
                if armed:
                    cand = hw - side * dist
                    if side > 0 and cand < c and cand > sl:
                        sl = cand
                    elif side < 0 and cand > c and cand < sl:
                        sl = cand

    now_ep = now_epoch if now_epoch is not None else datetime.now(timezone.utc).timestamp()
    if bars and now_ep >= deadline + 3600.0:
        ts, b = bars[-1]
        return finish(float(b["close"]), ts, "TIME")
    return {"status": "open", "exit_price": None, "exit_time": None, "reason": None,
            "r": None, "mfe_r": round(mfe, 4)}


def find_fill(
    *,
    direction: str,
    limit_price: float,
    bars: List[Tuple[float, Dict[str, Any]]],
    signal_epoch: float,
    ttl_hours: float,
    bar_sec: int = 300,
    now_epoch: Optional[float] = None,
) -> Tuple[str, Optional[int], Optional[float], Optional[float]]:
    """Return (state, index, fill_price, fill_epoch); state filled | expired | pending.

    A bar fills the order if it touches the limit and opened before expiry.
    A gap through the limit fills at the open (better price), as in the backtest.
    """
    side = 1.0 if _norm_dir(direction) == "BUY" else -1.0
    expiry = signal_epoch + ttl_hours * 3600.0
    covered_until = signal_epoch
    for i, (ts, b) in enumerate(bars):
        if ts >= expiry:
            break
        o = float(b.get("open", b["close"]))
        h = float(b["high"])
        low = float(b["low"])
        touched = (low <= limit_price) if side > 0 else (h >= limit_price)
        if touched:
            fp = min(limit_price, o) if side > 0 else max(limit_price, o)
            return "filled", i, fp, ts
        covered_until = max(covered_until, ts + bar_sec)
    now_ep = now_epoch if now_epoch is not None else datetime.now(timezone.utc).timestamp()
    if now_ep >= expiry + bar_sec and (covered_until >= expiry - 2 * bar_sec or now_ep >= expiry + 6 * 3600.0):
        return "expired", None, None, None
    return "pending", None, None, None


def _after(bars: List[Dict[str, Any]], epoch: float) -> List[Tuple[float, Dict[str, Any]]]:
    """Bars that opened at/after epoch (the whole bar is after the signal)."""
    from backend.services.shadow_tracker import bar_ts

    out = []
    for b in bars:
        ts = bar_ts(b)
        if ts is not None and ts + 1 >= epoch:
            out.append((ts, b))
    return out


def _from_fill(bars: List[Dict[str, Any]], fill_epoch: float, bar_sec: int) -> List[Tuple[float, Dict[str, Any]]]:
    """Bars from the bar that contains the fill onwards."""
    from backend.services.shadow_tracker import bar_ts

    out = []
    for b in bars:
        ts = bar_ts(b)
        if ts is not None and ts + bar_sec > fill_epoch + 1:
            out.append((ts, b))
    return out


def _atr_series(all_bars: List[Dict[str, Any]], sel: List[Tuple[float, Dict[str, Any]]]) -> List[Optional[float]]:
    from backend.services.shadow_tracker import bar_ts

    idx = {bar_ts(b): i for i, b in enumerate(all_bars)}
    out: List[Optional[float]] = []
    for ts, _ in sel:
        i = idx.get(ts)
        out.append(atr_from_bars(all_bars[:i]) if i is not None and i >= 2 else None)
    return out


def _actual_trade_outcome(db, row: Dict[str, Any], sig_ep: float) -> Optional[Dict[str, Any]]:
    """Executed market trade for this signal, if found; closed flag + R."""
    from backend.services.shadow_tracker import canonical_shadow_symbol

    canon = canonical_shadow_symbol(row["symbol"])
    cols = "id, symbol, direction, entry_price, exit_price, status, pnl, quantity, broker_metadata"
    try:
        if row.get("lp_market_trade_id"):
            found = db.execute(
                text(f"SELECT {cols} FROM trades WHERE id = :id"),
                {"id": int(row["lp_market_trade_id"])},
            ).mappings().all()
        else:
            found = db.execute(
                text(
                    f"""
                    SELECT {cols} FROM trades
                    WHERE strategy = :st AND direction = :d
                      AND timestamp >= :t0 AND timestamp <= :t1
                    ORDER BY timestamp ASC
                    """
                ),
                {
                    "st": row["strategy"],
                    "d": row["direction"],
                    "t0": _fmt(_epoch_to_naive(sig_ep - 15 * 60)),
                    "t1": _fmt(_epoch_to_naive(sig_ep + 3 * 3600)),
                },
            ).mappings().all()
            found = [r for r in found if canonical_shadow_symbol(r["symbol"]) == canon]
    except Exception as err:
        logger.debug("shadow limit: actual trade lookup failed: %s", err)
        return None
    if not found:
        return None
    t = found[0]
    if str(t["status"]).lower() != "closed" or t["exit_price"] is None:
        return {"trade_id": int(t["id"]), "closed": False}
    entry = float(t["entry_price"] or 0)
    r_dist = None
    try:
        meta = t["broker_metadata"]
        if isinstance(meta, str):
            meta = json.loads(meta)
        if isinstance(meta, dict) and meta.get("r_distance"):
            r_dist = float(meta["r_distance"])
    except Exception:
        r_dist = None
    if not r_dist:
        r_dist = float(row["lp_sl_dist"] or 0)
    if entry <= 0 or r_dist <= 0:
        return {"trade_id": int(t["id"]), "closed": False}
    side = 1.0 if _norm_dir(t["direction"]) == "BUY" else -1.0
    price_r = side * (float(t["exit_price"]) - entry) / r_dist
    r = price_r
    qty = float(t["quantity"] or 0)
    if t["pnl"] is not None and qty > 0:
        pnl_r = float(t["pnl"]) / (qty * r_dist)
        if abs(pnl_r) <= abs(price_r) + 3.0:
            r = pnl_r
    return {"trade_id": int(t["id"]), "closed": True, "r": round(r, 4)}


async def resolve_pending(
    *,
    bars_fetcher=None,
    session_factory=None,
    bind=None,
    now_epoch: Optional[float] = None,
) -> Dict[str, int]:
    """Advance shadow limit rows: pending -> filled/expired, filled -> closed."""
    stats = {"checked": 0, "filled": 0, "expired": 0, "closed": 0, "pending": 0, "open": 0, "errors": 0}
    if not enabled():
        stats["disabled"] = 1
        return stats
    try:
        if not _schema_done:
            ensure_schema(bind)
    except Exception as err:
        logger.warning("shadow limit schema error: %s", err)
        return stats
    sf = _session_factory(session_factory)
    now_ep = float(now_epoch if now_epoch is not None else datetime.now(timezone.utc).timestamp())
    db = sf()
    try:
        rows = [dict(r) for r in db.execute(
            text(
                """
                SELECT * FROM shadow_strategy_trades
                WHERE source = :src AND (
                    status IN (:p, :o)
                    OR (status IN (:e, :c)
                        AND (lp_market_source IS NULL OR lp_market_source <> 'actual')
                        AND signal_time >= :recent)
                )
                ORDER BY signal_time ASC LIMIT 500
                """
            ),
            {"src": SOURCE, "p": ST_PENDING, "o": ST_OPEN, "e": ST_EXPIRED, "c": ST_CLOSED,
             "recent": _fmt(_epoch_to_naive(now_ep - 7 * 86400))},
        ).mappings().all()]
    finally:
        db.close()
    if not rows:
        return stats

    from backend.services.shadow_strategy_tracker import _dt_to_epoch, _parse_dt
    from backend.services.shadow_tracker import bar_ts as _bts

    cache: Dict[str, Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]] = {}
    fetcher = bars_fetcher or fetch_bars
    params = _exit_params()

    for row in rows:
        stats["checked"] += 1
        try:
            sym = row["symbol"]
            if sym not in cache:
                b15 = await fetcher(sym, "15m", 1000)
                b5 = await fetcher(sym, "5m", 1500)
                cache[sym] = (b15 or [], b5 or [])
            b15, b5 = cache[sym]
            sig_ep = _dt_to_epoch(_parse_dt(row["signal_time"]))
            use5 = bool(b5) and (_bts(b5[0]) or 9e18) <= sig_ep
            fb, fb_sec = (b5, 300) if use5 else (b15, 900)
            d = row["direction"]
            side = 1.0 if d == "BUY" else -1.0
            status = row["status"]
            updates: Dict[str, Any] = {}

            if status == ST_PENDING:
                state, _fi, fp, fep = find_fill(
                    direction=d, limit_price=float(row["lp_limit_price"]), bars=_after(fb, sig_ep),
                    signal_epoch=sig_ep, ttl_hours=float(row["lp_ttl_hours"] or ttl_hours()),
                    bar_sec=fb_sec, now_epoch=now_ep,
                )
                if state == "filled":
                    status = ST_OPEN
                    updates.update(status=ST_OPEN, lp_status="filled", lp_fill_price=fp,
                                   lp_fill_time=_fmt(_epoch_to_naive(fep)), entry_price=fp)
                    row.update(updates)
                    stats["filled"] += 1
                elif state == "expired":
                    status = ST_EXPIRED
                    updates.update(status=ST_EXPIRED, lp_status="expired",
                                   resolved_at=_fmt(_epoch_to_naive(now_ep)))
                    stats["expired"] += 1
                else:
                    stats["pending"] += 1

            if status == ST_OPEN:
                fill_ep = _dt_to_epoch(_parse_dt(row["lp_fill_time"]))
                fp = float(row["lp_fill_price"])
                sim_all = b15 if b15 else fb
                sim_sec = 900 if b15 else fb_sec
                sel = _from_fill(sim_all, fill_ep, sim_sec)
                sl_dist = float(row["lp_sl_dist"])
                tp_dist = float(row["lp_tp_dist"]) if row["lp_tp_dist"] else None
                res = simulate_exit(
                    direction=d, entry=fp, sl_dist=sl_dist, tp_dist=tp_dist, bars=sel,
                    exit_model=row["lp_exit_model"], start_epoch=fill_ep,
                    max_hold_hours=float(row["max_hold_hours"] or 48.0),
                    fill_bar_first=True, now_epoch=now_ep, params=params,
                    atr_series=_atr_series(sim_all, sel),
                )
                if res["status"] == "closed":
                    status = ST_CLOSED
                    updates.update(
                        status=ST_CLOSED, exit_price=res["exit_price"],
                        exit_time=_fmt(res["exit_time"]), exit_reason=res["reason"],
                        pnl_r=res["r"], mfe_r=res["mfe_r"],
                        stop_loss=fp - side * sl_dist,
                        take_profit=(fp + side * tp_dist) if tp_dist else None,
                        resolved_at=_fmt(_epoch_to_naive(now_ep)),
                    )
                    row["pnl_r"] = res["r"]
                    stats["closed"] += 1
                else:
                    stats["open"] += 1

            if status in (ST_OPEN, ST_CLOSED, ST_EXPIRED):
                sim_all = b15 if b15 else fb
                sel_m = _after(sim_all, sig_ep)
                atr_m = _atr_series(sim_all, sel_m)
                hold = float(row["max_hold_hours"] or 48.0)
                sp = float(row["lp_signal_price"])
                sl_dist = float(row["lp_sl_dist"])
                tp_dist = float(row["lp_tp_dist"]) if row["lp_tp_dist"] else None
                mk = simulate_exit(
                    direction=d, entry=sp, sl_dist=sl_dist, tp_dist=tp_dist, bars=sel_m,
                    exit_model=row["lp_exit_model"], start_epoch=sig_ep, max_hold_hours=hold,
                    now_epoch=now_ep, params=params, atr_series=atr_m,
                )
                sh = simulate_exit(
                    direction="SELL", entry=sp, sl_dist=sl_dist, tp_dist=tp_dist, bars=sel_m,
                    exit_model=row["lp_exit_model"], start_epoch=sig_ep, max_hold_hours=hold,
                    now_epoch=now_ep, params=params, atr_series=atr_m,
                )
                db = sf()
                try:
                    actual = _actual_trade_outcome(db, row, sig_ep)
                finally:
                    db.close()
                if actual and actual.get("closed"):
                    updates.update(lp_market_r=actual["r"], lp_market_source="actual",
                                   lp_market_trade_id=actual["trade_id"],
                                   lp_market_exit_reason="actual_trade")
                elif mk["status"] == "closed":
                    updates.update(lp_market_r=mk["r"], lp_market_source="simulated",
                                   lp_market_exit_reason=mk["reason"])
                    if actual:
                        updates["lp_market_trade_id"] = actual["trade_id"]
                else:
                    updates["lp_market_source"] = "pending"
                    if actual:
                        updates["lp_market_trade_id"] = actual["trade_id"]
                if sh["status"] == "closed":
                    updates.update(lp_short_r=sh["r"], lp_short_exit_reason=sh["reason"])

                if status == ST_EXPIRED:
                    lim_r: Optional[float] = 0.0   # no trade taken
                elif status == ST_CLOSED:
                    lim_r = row.get("pnl_r")
                else:
                    lim_r = None
                if lim_r is not None and updates.get("lp_market_r") is not None:
                    updates["lp_diff_vs_market_r"] = round(float(lim_r) - float(updates["lp_market_r"]), 4)
                if lim_r is not None and updates.get("lp_short_r") is not None:
                    updates["lp_diff_vs_short_r"] = round(float(lim_r) - float(updates["lp_short_r"]), 4)

            if updates:
                sets = ", ".join(f"{k} = :{k}" for k in updates)
                updates["id"] = row["id"]
                db = sf()
                try:
                    db.execute(text(f"UPDATE shadow_strategy_trades SET {sets} WHERE id = :id"), updates)
                    db.commit()
                finally:
                    db.close()
        except Exception as err:
            stats["errors"] += 1
            logger.warning("shadow limit resolve error row %s: %s", row.get("id"), err)
    if stats["filled"] or stats["expired"] or stats["closed"]:
        logger.info("SHADOW_LIMIT_PULLBACK pass: %s", stats)
    return stats


async def run_loop(interval_sec: int = 300) -> None:
    """Background loop; does nothing while the flag is off."""
    await asyncio.sleep(60)
    logged = False
    while True:
        try:
            if enabled():
                if not logged:
                    ensure_schema()
                    logger.info(
                        "SHADOW_LIMIT_PULLBACK enabled: offset=%.2f ATR ttl=%.0fh strategies=%s",
                        offset_atr(), ttl_hours(), ",".join(sorted(strategies())),
                    )
                    logged = True
                await resolve_pending()
        except asyncio.CancelledError:
            raise
        except Exception as err:
            logger.warning("shadow limit pullback loop error: %s", err)
        await asyncio.sleep(max(60, int(interval_sec)))


def _mean(xs: List[float]) -> Optional[float]:
    return round(sum(xs) / len(xs), 4) if xs else None


def summarize(days: float = 7.0, session_factory=None, bind=None) -> Dict[str, Any]:
    if not _schema_done:
        ensure_schema(bind)
    sf = _session_factory(session_factory)
    since = _fmt(_epoch_to_naive(datetime.now(timezone.utc).timestamp() - float(days) * 86400))
    db = sf()
    try:
        rows = [dict(r) for r in db.execute(
            text("SELECT * FROM shadow_strategy_trades WHERE source = :src AND signal_time >= :s ORDER BY signal_time"),
            {"src": SOURCE, "s": since},
        ).mappings().all()]
    finally:
        db.close()

    def agg(rs: List[Dict[str, Any]]) -> Dict[str, Any]:
        filled = [r for r in rs if r["lp_status"] == "filled"]
        closed = [r for r in filled if r["status"] == ST_CLOSED and r["pnl_r"] is not None]
        expired = [r for r in rs if r["lp_status"] == "expired"]
        decided = len(filled) + len(expired)
        paired = [r for r in closed if r["lp_market_r"] is not None]
        done = [r for r in rs if r["lp_status"] in ("filled", "expired")]
        lim_all = [float(r["pnl_r"]) for r in closed] + [0.0] * len(expired)
        return {
            "signals": len(rs),
            "pending": sum(1 for r in rs if r["lp_status"] == "pending"),
            "filled": len(filled),
            "filled_open": len(filled) - len(closed),
            "expired": len(expired),
            "fill_rate_pct": round(100.0 * len(filled) / decided, 1) if decided else None,
            "limit_closed": len(closed),
            "limit_avg_r_closed": _mean([float(r["pnl_r"]) for r in closed]),
            "limit_avg_r_incl_expired_as_0": _mean(lim_all),
            "market_avg_r": _mean([float(r["lp_market_r"]) for r in done if r["lp_market_r"] is not None]),
            "always_short_avg_r": _mean([float(r["lp_short_r"]) for r in done if r["lp_short_r"] is not None]),
            "paired_n": len(paired),
            "paired_limit_avg_r": _mean([float(r["pnl_r"]) for r in paired]),
            "paired_market_avg_r": _mean([float(r["lp_market_r"]) for r in paired]),
            "paired_diff_avg_r": _mean([float(r["pnl_r"]) - float(r["lp_market_r"]) for r in paired]),
            "market_actual_n": sum(1 for r in rs if r["lp_market_source"] == "actual"),
        }

    groups: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        groups.setdefault(f"{r['strategy']}|{r['symbol']}", []).append(r)
    keys = (
        "id", "signal_time", "symbol", "strategy", "direction", "lp_status", "status",
        "lp_signal_price", "lp_limit_price", "lp_atr_15m", "lp_atr_1h", "lp_atr_basis",
        "lp_fill_time", "lp_fill_price", "exit_time", "exit_reason", "pnl_r", "lp_market_r",
        "lp_market_source", "lp_market_trade_id", "lp_short_r", "lp_diff_vs_market_r",
        "lp_diff_vs_short_r",
    )
    return {
        "enabled": enabled(),
        "offset_atr": offset_atr(),
        "ttl_hours": ttl_hours(),
        "strategies": sorted(strategies()),
        "days": days,
        "note": "Shadow only. Expired limit = 0R. R is gross of fees. SL/TP distances are re-anchored to the fill price.",
        "overall": agg(rows),
        "by_strategy_symbol": {k: agg(v) for k, v in sorted(groups.items())},
        "rows": [{k: r.get(k) for k in keys} for r in rows],
    }

"""Log-only "devil's advocate" pre-trade review (paper / demo only).

Why: a cheap second opinion that argues AGAINST each paper/demo entry
("build the strongest case against this trade, flag what is unaccounted for,
and say what should be verified") is recorded next to the trade so it can be
scored later against the real PnL.  It is an experiment, not a gate.

HARD GUARANTEES
    * Default OFF.  ``DEVILS_ADVOCATE_LOG_ONLY`` must be truthy.
    * It never blocks, delays, resizes or changes an order.  The review is
      scheduled AFTER the order was submitted, as a fire-and-forget asyncio
      task; the caller gets ``True/False`` back immediately and nothing can
      raise into the trading path (every entry point is wrapped).
    * Paper / demo only: the Binance path requires the local paper route
      (never live Binance); the cTrader path requires a non-live account
      (``account_uses_live_host()`` is False).
    * One LLM call per order, hard timeout (default 30s; OmniRoute auto/* takes ~19s from the QT VPS, so 8s timed out every call), daily call cap
      (default 50, persisted via the events table so a restart cannot reset it).
    * Cheap route only: OmniRoute ``auto/*`` preset (default ``auto/fast``)
      through the repo's own router config.  NO fallback chain - the router's
      normal chain ends in Sonnet/Anthropic and must never be reached from here.

Flags
    DEVILS_ADVOCATE_LOG_ONLY=true            enable (default false)
    DEVILS_ADVOCATE_DAILY_CAP=50             max LLM calls per UTC day (0 = none)
    DEVILS_ADVOCATE_TIMEOUT_SECONDS=30       hard per-call timeout (max 45)
    DEVILS_ADVOCATE_MODEL=auto/fast          any OmniRoute auto/* preset (others ignored)
    DEVILS_ADVOCATE_MAX_TOKENS=350           completion cap
    DEVILS_ADVOCATE_COST_IN_PER_MTOK=0       USD per 1M prompt tokens (cost estimate only)
    DEVILS_ADVOCATE_COST_OUT_PER_MTOK=0      USD per 1M completion tokens

Results live in ``devils_advocate_events`` (created additively by
``init_db_schema`` / ``ensure_table``).  ``devils_advocate_report`` joins the
closed Trade PnL.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

ROUTE_BINANCE_PAPER = "binance_paper"
ROUTE_CTRADER_DEMO = "ctrader_demo"
VERDICTS = ("take", "caution", "skip")
DEFAULT_MODEL = "auto/fast"
_MAX_IN_FLIGHT = 2
_MAX_CONTRA_CHARS = 700

# Only these cTrader candidate feature keys are shown to the model.
_FEATURE_KEYS = (
    "last_close", "atr", "rsi", "adx", "ema_fast", "ema_slow", "trend", "h1_trend",
    "volatility_pct", "recent_high", "recent_low",
)

SYSTEM_PROMPT = (
    "You are a skeptical risk reviewer for a small automated trading account. "
    "You are shown ONE trade that was just opened on a paper/demo account. "
    "Build the strongest case against this trade, flag what is unaccounted for, "
    "and say what should be verified. Use only the data given; do not invent prices or news. "
    "Reply with ONE strict JSON object and nothing else, with exactly these keys: "
    '{"contra_case": "<max 60 words: strongest case against, what is unaccounted for, what to verify>", '
    '"risk_score": <integer 0-100, higher = more likely to lose>, '
    '"verdict": "take" | "caution" | "skip"}'
)


# ── flags ────────────────────────────────────────────────────────────────────
def _truthy(raw: Optional[str]) -> bool:
    return (raw or "").strip().lower() in ("1", "true", "yes", "on")


def enabled() -> bool:
    return _truthy(os.getenv("DEVILS_ADVOCATE_LOG_ONLY", "false"))


def _env_num(name: str, default: float, cast=float, minimum: float = 0.0) -> Any:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = cast(raw)
    except (TypeError, ValueError):
        return default
    if isinstance(val, float) and not math.isfinite(val):
        return default
    return val if val >= minimum else default


def daily_cap() -> int:
    return int(_env_num("DEVILS_ADVOCATE_DAILY_CAP", 50, int, 0))


def timeout_seconds() -> float:
    # 8s (old default) was below OmniRoute's ~19s round trip and its own 20s
    # timeout floor, so all 34 events on 4-8 Dec timed out. The review runs
    # fire-and-forget after the order, so a longer wait never delays trading.
    t = float(_env_num("DEVILS_ADVOCATE_TIMEOUT_SECONDS", 30.0, float, 0.5))
    return min(t, 45.0)


def max_tokens() -> int:
    return max(64, int(_env_num("DEVILS_ADVOCATE_MAX_TOKENS", 350, int, 1)))


def model_preset() -> str:
    """OmniRoute auto/* preset only - anything else falls back to auto/fast."""
    from backend.llm.router import _OMNIROUTE_PRESETS

    raw = (os.getenv("DEVILS_ADVOCATE_MODEL") or "").strip()
    return raw if raw in _OMNIROUTE_PRESETS else DEFAULT_MODEL


# ── paper / demo guards ──────────────────────────────────────────────────────
def paper_crypto_route_active() -> bool:
    """True only when crypto orders go to the local paper engine (never live Binance)."""
    try:
        from backend.services.trading_mode import (
            BINANCE_PAPER_SESSION_ID,
            TradingMode,
            binance_order_session_id,
            get_trading_mode,
            live_binance_orders_allowed,
        )

        if live_binance_orders_allowed():
            return False
        if binance_order_session_id() == BINANCE_PAPER_SESSION_ID:
            return True
        return get_trading_mode() == TradingMode.PAPER
    except Exception:
        return False


def ctrader_demo_active() -> bool:
    """True when the cTrader account is NOT a confirmed live-money account."""
    try:
        from backend.services.ctrader_oauth import account_uses_live_host

        return not account_uses_live_host()
    except Exception:
        return False  # cannot classify -> not eligible


def route_eligible(route: str) -> bool:
    if route == ROUTE_BINANCE_PAPER:
        return paper_crypto_route_active()
    if route == ROUTE_CTRADER_DEMO:
        return ctrader_demo_active()
    return False


# ── daily cap (in-memory burst guard + DB-backed, restart-safe) ──────────────
_lock = threading.Lock()
_cap_state: Dict[str, Any] = {"day": None, "n": 0}
_in_flight = 0
_tasks: "set[asyncio.Task]" = set()


def _utc_day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _reserve_slot() -> bool:
    """Reserve one call for today (in-memory).  False = cap reached or too many in flight."""
    global _in_flight
    cap = daily_cap()
    if cap <= 0:
        return False
    with _lock:
        day = _utc_day()
        if _cap_state["day"] != day:
            _cap_state["day"], _cap_state["n"] = day, 0
        if _cap_state["n"] >= cap or _in_flight >= _MAX_IN_FLIGHT:
            return False
        _cap_state["n"] += 1
        _in_flight += 1
        return True


def _release_flight() -> None:
    global _in_flight
    with _lock:
        _in_flight = max(0, _in_flight - 1)


def _calls_today_db() -> int:
    """LLM calls already made today (UTC), from the events table.  0 if unreadable."""
    try:
        from backend.database.connection import SessionLocal
        from backend.database.models import DevilsAdvocateEvent

        start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        with SessionLocal() as db:
            return int(
                db.query(DevilsAdvocateEvent).filter(DevilsAdvocateEvent.created_at >= start).count()
            )
    except Exception as exc:
        logger.debug("devils_advocate: calls_today lookup failed: %s", exc)
        return 0


def _reset_for_tests() -> None:
    global _in_flight
    with _lock:
        _cap_state["day"], _cap_state["n"] = None, 0
        _in_flight = 0


# ── prompt / response ────────────────────────────────────────────────────────
def _num(v: Any, nd: int = 6) -> Optional[float]:
    try:
        f = float(v)
        return round(f, nd) if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def build_context(
    *,
    symbol: str,
    direction: str,
    entry_price: Any,
    stop_loss: Any,
    take_profit: Any,
    strategy: Any = None,
    confidence: Any = None,
    reason: Any = None,
    features: Optional[Dict[str, Any]] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Compact, secret-free snapshot of what the model is shown."""
    entry, sl, tp = _num(entry_price), _num(stop_loss), _num(take_profit)
    ctx: Dict[str, Any] = {
        "symbol": str(symbol or "").upper(),
        "side": str(direction or "").upper(),
        "entry": entry,
        "stop_loss": sl,
        "take_profit": tp,
        "strategy": (str(strategy)[:60] if strategy else None),
        "strategy_confidence": _num(confidence, 3),
        "strategy_reason": (str(reason)[:500] if reason else None),
    }
    if entry and sl is not None and tp is not None and abs(entry - sl) > 0:
        ctx["reward_to_risk"] = round(abs(tp - entry) / abs(entry - sl), 2)
        ctx["stop_distance_pct"] = round(abs(entry - sl) / abs(entry) * 100.0, 3)
    if features:
        ind = {k: features[k] for k in _FEATURE_KEYS if k in features and features[k] is not None}
        if ind:
            ctx["indicators"] = ind
    if extra:
        ctx["extra"] = {str(k)[:40]: v for k, v in extra.items() if v is not None}
    return ctx


def build_prompt(ctx: Dict[str, Any]) -> str:
    return (
        "Trade just opened on a paper/demo account:\n"
        + json.dumps(ctx, default=str, separators=(",", ":"))
        + "\nBuild the strongest case against this trade, flag what is unaccounted for, "
        "and say what should be verified. Return the JSON object only."
    )


def parse_response(text: str) -> Optional[Dict[str, Any]]:
    """Strict-ish parse.  None unless verdict and a 0-100 score are valid."""
    from backend.llm.router import _clean_and_parse_json

    try:
        data = _clean_and_parse_json(text)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    verdict = str(data.get("verdict", "")).strip().lower()
    if verdict not in VERDICTS:
        return None
    try:
        score = float(data.get("risk_score"))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(score) or score < 0 or score > 100:
        return None
    contra = str(data.get("contra_case") or "").strip()
    if not contra:
        return None
    return {"verdict": verdict, "risk_score": int(round(score)), "contra_case": contra[:_MAX_CONTRA_CHARS]}


def _est_tokens(text: str) -> int:
    return max(1, int(len(text or "") / 4))


def _est_cost(prompt_tokens: int, completion_tokens: int) -> float:
    rin = float(_env_num("DEVILS_ADVOCATE_COST_IN_PER_MTOK", 0.0, float, 0.0))
    rout = float(_env_num("DEVILS_ADVOCATE_COST_OUT_PER_MTOK", 0.0, float, 0.0))
    return round((prompt_tokens * rin + completion_tokens * rout) / 1_000_000.0, 8)


# ── the single LLM call (cheapest router route, no fallback chain) ───────────
async def _call_llm(prompt: str, system: str, timeout: float) -> Tuple[str, str]:
    """One OmniRoute auto/* call via the repo's router config.  Returns (text, model)."""
    from dataclasses import replace

    from backend.llm import router as llm_router

    cfg = llm_router.pick_model("general")  # OmniRoute primary (same pick the chain uses first)
    cfg = replace(cfg, name=model_preset(), max_tokens=max_tokens(), temperature=0.2)
    cfg = llm_router.sanitize_provider_config(cfg, "general") or cfg
    if cfg.provider.lower() != "omniroute":
        raise RuntimeError(f"devils_advocate refuses non-OmniRoute primary ({cfg.provider})")
    key = llm_router.get_api_key(cfg)
    if not key:
        raise RuntimeError("OMNIROUTE_API_KEY not configured")
    text = await llm_router._invoke_provider(
        cfg, key, prompt, system, 0.2, max_tokens(), True, timeout=timeout,
    )
    return text, cfg.name


# ── persistence ──────────────────────────────────────────────────────────────
def ensure_table() -> None:
    from backend.database.connection import Base, engine
    from backend.database.models import DevilsAdvocateEvent

    Base.metadata.create_all(bind=engine, tables=[DevilsAdvocateEvent.__table__])


def _resolve_trade_id(db: Any, order_id: Optional[str], symbol: str) -> Optional[int]:
    if not order_id:
        return None
    from backend.database.models import Trade

    row = (
        db.query(Trade)
        .filter(Trade.symbol == symbol.upper())
        .filter((Trade.broker_order_id == str(order_id)) | (Trade.binance_order_id == str(order_id)))
        .order_by(Trade.id.desc())
        .first()
    )
    return int(row.id) if row else None


def _persist(row: Dict[str, Any]) -> None:
    """Blocking DB write (run in a thread).  Never raises."""
    try:
        from backend.database.connection import SessionLocal
        from backend.database.models import DevilsAdvocateEvent

        with SessionLocal() as db:
            if not row.get("trade_id"):
                try:
                    row["trade_id"] = _resolve_trade_id(db, row.get("order_id"), row.get("symbol") or "")
                except Exception:
                    pass
            db.add(DevilsAdvocateEvent(**row))
            db.commit()
    except Exception as exc:  # table missing, DB locked, ...
        logger.warning("devils_advocate persist failed (%s); event dropped", exc)


async def _review(job: Dict[str, Any]) -> None:
    """Background task body.  Swallows everything."""
    ctx = job["context"]
    row: Dict[str, Any] = {
        "route": job["route"], "mode": job["mode"], "symbol": ctx["symbol"],
        "direction": ctx["side"], "strategy": ctx.get("strategy"),
        "entry_price": ctx.get("entry"), "stop_loss": ctx.get("stop_loss"),
        "take_profit": ctx.get("take_profit"), "quantity": job.get("quantity"),
        "risk_usd": job.get("risk_usd"), "signal_id": job.get("signal_id"),
        "order_id": job.get("order_id"), "trade_id": job.get("trade_id"),
        "model": model_preset(), "context": ctx, "status": "error",
    }
    t0 = time.monotonic()
    try:
        cap = daily_cap()
        if await asyncio.to_thread(_calls_today_db) >= cap:
            logger.info("devils_advocate: daily cap (%s) reached (DB); skipping %s", cap, ctx["symbol"])
            return
        prompt = build_prompt(ctx)
        timeout = timeout_seconds()
        try:
            text, model = await asyncio.wait_for(_call_llm(prompt, SYSTEM_PROMPT, timeout), timeout=timeout)
            row["model"] = model
        except (asyncio.TimeoutError, TimeoutError):
            row.update(status="timeout", error=f"timeout after {timeout:.1f}s")
            text = None
        row["latency_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
        row["prompt_tokens"] = _est_tokens(SYSTEM_PROMPT + prompt)
        if text is not None:
            row["completion_tokens"] = _est_tokens(text)
            row["cost_usd"] = _est_cost(row["prompt_tokens"], row["completion_tokens"])
            parsed = parse_response(text)
            if parsed:
                row.update(parsed, status="ok")
                logger.info(
                    "[DEVILS ADVOCATE][LOG-ONLY] %s %s verdict=%s score=%s (%.0fms): %s",
                    ctx["symbol"], ctx["side"], parsed["verdict"], parsed["risk_score"],
                    row["latency_ms"], parsed["contra_case"][:160],
                )
            else:
                row.update(status="parse_error", error=(text or "")[:300])
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        row["latency_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
        row.update(status="error", error=f"{type(exc).__name__}: {exc}"[:300])
        logger.warning("devils_advocate: review failed for %s (ignored): %s", ctx.get("symbol"), exc)
    finally:
        _release_flight()
    try:
        await asyncio.to_thread(_persist, row)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("devils_advocate: persist task failed (ignored): %s", exc)


# ── public hooks (called from the trading paths AFTER the order was submitted) ──
def _schedule(route: str, mode: str, ctx: Dict[str, Any], **job_extra: Any) -> bool:
    """Reserve a slot and spawn the task.  Never raises, never blocks."""
    if not enabled() or not route_eligible(route):
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False  # no running loop: skip rather than block
    if not _reserve_slot():
        logger.info("devils_advocate: cap/in-flight limit reached; skipping %s", ctx.get("symbol"))
        return False
    try:
        task = loop.create_task(_review({"route": route, "mode": mode, "context": ctx, **job_extra}))
    except Exception:  # pragma: no cover - defensive
        _release_flight()
        return False
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return True


def review_binance_paper_entry(
    *,
    symbol: str,
    direction: str,
    entry_price: Any,
    stop_loss: Any,
    take_profit: Any,
    quantity: Any = None,
    strategy: Any = None,
    confidence: Any = None,
    reason: Any = None,
    order_id: Any = None,
    trade_id: Any = None,
    extra: Optional[Dict[str, Any]] = None,
) -> bool:
    """Hook for the Binance paper path (trading_loop).  Safe to call unconditionally."""
    try:
        if not enabled():
            return False
        ctx = build_context(
            symbol=symbol, direction=direction, entry_price=entry_price, stop_loss=stop_loss,
            take_profit=take_profit, strategy=strategy, confidence=confidence, reason=reason,
            extra=extra,
        )
        qty = _num(quantity)
        risk = None
        if qty and ctx["entry"] and ctx["stop_loss"] is not None:
            risk = round(qty * abs(ctx["entry"] - ctx["stop_loss"]), 6) or None
        return _schedule(
            ROUTE_BINANCE_PAPER, "paper", ctx, quantity=qty, risk_usd=risk,
            order_id=(str(order_id) if order_id else None),
            trade_id=(int(trade_id) if trade_id else None),
        )
    except Exception as exc:
        logger.debug("devils_advocate binance hook ignored: %s", exc)
        return False


def review_candidate_entry(cand: Dict[str, Any], *, order_id: Any = None, quantity: Any = None) -> bool:
    """Hook for SignalCandidateEngine.execute_candidate (cTrader demo, or the paper crypto session)."""
    try:
        if not enabled():
            return False
        broker = str(cand.get("broker") or "")
        route = ROUTE_CTRADER_DEMO if broker == "ctrader" else ROUTE_BINANCE_PAPER
        ctx = build_context(
            symbol=cand.get("symbol"), direction=cand.get("direction"),
            entry_price=cand.get("entry_price"), stop_loss=cand.get("stop_loss"),
            take_profit=cand.get("take_profit"), strategy=cand.get("strategy"),
            confidence=cand.get("confidence"), reason=cand.get("reason"),
            features=cand.get("features") or {},
            extra={"timing_mode": str(cand.get("timing_mode") or "") or None,
                   "side_inverted": cand.get("side_inverted") or None},
        )
        sizing = cand.get("sizing") or {}
        risk = _num(sizing.get("risk_usd"))
        return _schedule(
            route, "demo" if broker == "ctrader" else "paper", ctx,
            quantity=_num(quantity), risk_usd=risk, signal_id=str(cand.get("id") or "") or None,
            order_id=(str(order_id) if order_id else None),
        )
    except Exception as exc:
        logger.debug("devils_advocate candidate hook ignored: %s", exc)
        return False


# ── reporting ────────────────────────────────────────────────────────────────
def _pearson(xs: List[float], ys: List[float]) -> Optional[float]:
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx <= 0 or syy <= 0:
        return None
    return round(sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / math.sqrt(sxx * syy), 3)


def _event_r(ev: Any, trade: Any) -> Optional[float]:
    """Realised R: pnl / 1R, with 1R = the sizing risk_usd, else qty*|entry-SL|."""
    try:
        if trade.pnl is None:
            return None
        risk = float(ev.risk_usd) if ev.risk_usd else 0.0
        if risk <= 0:
            risk = abs(float(trade.entry_price) - float(trade.stop_loss)) * float(trade.quantity)
        return float(trade.pnl) / risk if risk > 0 else None
    except (TypeError, ValueError):
        return None


def devils_advocate_report(days: int = 30, db: Any = None) -> Dict[str, Any]:
    """Win rate, avg R and PF by verdict (closed trades), plus the score correlation.

    ``by_verdict`` only counts OK reviews that are linked to a CLOSED trade for the
    outcome columns.  R uses the sizing risk_usd where known (cTrader min-lot sizing
    can make real risk larger than nominal, so treat R as approximate).
    """
    from backend.database.models import DevilsAdvocateEvent, Trade

    own = db is None
    if own:
        from backend.database.connection import SessionLocal

        db = SessionLocal()
    try:
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        events = db.query(DevilsAdvocateEvent).filter(DevilsAdvocateEvent.created_at >= cutoff).all()
        ids = {e.trade_id for e in events if e.trade_id}
        trades: Dict[int, Any] = {}
        if ids:
            trades = {t.id: t for t in db.query(Trade).filter(Trade.id.in_(ids)).all()}
        today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        calls_today = sum(
            1 for e in events
            if e.created_at is not None and _aware(e.created_at) >= today_start
        )
    finally:
        if own:
            db.close()

    status_counts: Dict[str, int] = {}
    for e in events:
        status_counts[e.status] = status_counts.get(e.status, 0) + 1
    ok = [e for e in events if e.status == "ok" and e.verdict in VERDICTS]
    lat = [float(e.latency_ms) for e in events if e.latency_ms is not None]
    cost = sum(float(e.cost_usd or 0.0) for e in events)

    by: Dict[str, Dict[str, Any]] = {
        v: {"verdict": v, "reviews": 0, "closed": 0, "wins": 0, "gross_win": 0.0,
            "gross_loss": 0.0, "r_sum": 0.0, "r_n": 0, "score_sum": 0.0}
        for v in VERDICTS
    }
    sx: List[float] = []
    s_r: List[float] = []
    s_win: List[float] = []
    for e in ok:
        row = by[e.verdict]
        row["reviews"] += 1
        row["score_sum"] += float(e.risk_score or 0)
        tr = trades.get(e.trade_id)
        if not tr or tr.status != "closed" or tr.pnl is None:
            continue
        pnl = float(tr.pnl)
        row["closed"] += 1
        if pnl > 0:
            row["wins"] += 1
            row["gross_win"] += pnl
        else:
            row["gross_loss"] += -pnl
        r = _event_r(e, tr)
        if r is not None:
            row["r_sum"] += r
            row["r_n"] += 1
            sx.append(float(e.risk_score or 0))
            s_r.append(r)
            s_win.append(1.0 if pnl > 0 else 0.0)

    out_rows = []
    for v in VERDICTS:
        row = by[v]
        n = row["closed"]
        out_rows.append({
            "verdict": v,
            "reviews": row["reviews"],
            "closed": n,
            "avg_score": round(row["score_sum"] / row["reviews"], 1) if row["reviews"] else None,
            "win_rate": round(row["wins"] / n, 3) if n else None,
            "avg_r": round(row["r_sum"] / row["r_n"], 3) if row["r_n"] else None,
            "gross_win": round(row["gross_win"], 4),
            "gross_loss": round(row["gross_loss"], 4),
            # None when there are no losses yet (JSON cannot carry inf).
            "profit_factor": round(row["gross_win"] / row["gross_loss"], 2) if row["gross_loss"] > 0 else None,
        })
    return {
        "days": days,
        "enabled": enabled(),
        "calls_today": calls_today,
        "daily_cap": daily_cap(),
        "events": len(events),
        "status_counts": status_counts,
        "avg_latency_ms": round(sum(lat) / len(lat), 1) if lat else None,
        "est_cost_usd": round(cost, 6),
        "by_verdict": out_rows,
        # Negative = a high risk score really did predict worse trades (the hoped-for sign).
        "score_corr_r": _pearson(sx, s_r),
        "score_corr_win": _pearson(sx, s_win),
        "scored_trades": len(sx),
        "note": "log-only experiment; judge only once each verdict has >= ~30 closed trades",
    }


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

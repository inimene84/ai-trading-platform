"""Strategy Mandate Guard & Run Card Telemetry (Vibe-inspired governance lease).

Gives every live/demo strategy a bounded risk mandate:
  * max cumulative net loss since MANDATE_START_UTC (default $25.00),
  * max consecutive losing trades (default 5),
  * minimum profit factor after N closed trades (default PF >= 0.90 after 20 trades).

When a strategy breaches its mandate on real non-simulated closed trades, it
automatically demotes itself to SHADOW_ONLY — continuing to log shadow signals
for evaluation without submitting broker orders until reset or reviewed.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_CACHE_TTL_SEC = 30.0
_mandate_cache: Dict[tuple[str, str], tuple[float, "MandateStatus"]] = {}


def clear_mandate_cache() -> None:
    _mandate_cache.clear()


def mandate_enabled() -> bool:
    return (os.getenv("MANDATE_ENABLED", "false") or "false").strip().lower() in {
        "1", "true", "yes", "on",
    }


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return float(default)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return float(default)


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return int(default)
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return int(default)


def _parse_start_utc() -> datetime:
    raw = (os.getenv("MANDATE_START_UTC") or "").strip()
    if raw:
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            logger.warning("Invalid MANDATE_START_UTC=%r; falling back to rolling window", raw)
    days = max(1, _env_int("MANDATE_WINDOW_DAYS", 14))
    return datetime.now(timezone.utc) - timedelta(days=days)


@dataclass(frozen=True)
class MandateStatus:
    strategy: str
    broker: str
    enabled: bool
    state: str  # "ACTIVE" | "REVOKED_TO_SHADOW" | "DISABLED"
    revoked: bool
    reason: str
    window_start_utc: str
    closed_trades: int
    wins: int
    losses: int
    net_pnl_usd: float
    profit_factor: Optional[float]
    consecutive_losses: int
    max_loss_usd: float
    remaining_loss_budget_usd: float
    max_consecutive_losses: int

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def evaluate_strategy_mandate(
    strategy: str,
    *,
    broker: str = "ctrader",
    db: Any = None,
    use_cache: bool = True,
) -> MandateStatus:
    strat_key = (strategy or "").strip().upper()
    broker_key = (broker or "ctrader").strip().lower()
    max_loss = max(1.0, _env_float("MANDATE_MAX_LOSS_USD", 25.0))
    max_consec = max(1, _env_int("MANDATE_MAX_CONSEC_LOSSES", 5))
    min_pf_trades = max(5, _env_int("MANDATE_MIN_TRADES_FOR_PF", 20))
    min_pf = max(0.1, _env_float("MANDATE_MIN_PF", 0.90))
    start_dt = _parse_start_utc()

    if not mandate_enabled() or not strat_key:
        return MandateStatus(
            strategy=strat_key,
            broker=broker_key,
            enabled=False,
            state="DISABLED",
            revoked=False,
            reason="mandate disabled",
            window_start_utc=start_dt.isoformat(),
            closed_trades=0,
            wins=0,
            losses=0,
            net_pnl_usd=0.0,
            profit_factor=None,
            consecutive_losses=0,
            max_loss_usd=max_loss,
            remaining_loss_budget_usd=max_loss,
            max_consecutive_losses=max_consec,
        )

    cache_key = (broker_key, strat_key)
    now_mono = time.monotonic()
    if use_cache and db is None:
        hit = _mandate_cache.get(cache_key)
        if hit and (now_mono - hit[0]) < _CACHE_TTL_SEC:
            return hit[1]

    own_db = False
    session = db
    try:
        if session is None:
            from backend.database.connection import SessionLocal
            session = SessionLocal()
            own_db = True
        from backend.database.models import Trade

        start_naive = start_dt.replace(tzinfo=None)
        q = (
            session.query(Trade)
            .filter(
                Trade.status == "closed",
                Trade.pnl.isnot(None),
                Trade.strategy == strat_key,
                Trade.closed_at >= start_naive,
                Trade.timestamp >= start_naive,
            )
            .order_by(Trade.closed_at.asc(), Trade.id.asc())
        )
        rows = [
            r for r in q.all()
            if str(r.broker or "").lower().startswith(broker_key)
            and not str(r.broker_order_id or "").startswith("sim_ct_")
            and "(simulated)" not in str(r.notes or "").lower()
            and str(r.broker or "").lower() != "ctrader:paper"
        ]
    except Exception as err:
        logger.debug("Mandate DB lookup skipped for %s: %s", strat_key, err)
        rows = []
    finally:
        if own_db and session is not None:
            try:
                session.close()
            except Exception:
                pass

    pnls = [float(r.pnl or 0.0) for r in rows]
    n = len(pnls)
    wins = sum(1 for p in pnls if p > 0)
    losses = n - wins
    net_pnl = round(sum(pnls), 2)
    gross_w = sum(p for p in pnls if p > 0)
    gross_l = abs(sum(p for p in pnls if p < 0))
    pf: Optional[float] = round(gross_w / gross_l, 2) if gross_l > 0 else (99.0 if gross_w > 0 else None)

    consec_losses = 0
    for p in reversed(pnls):
        if p < 0:
            consec_losses += 1
        elif p > 0:
            break

    revoked = False
    reasons: List[str] = []
    if net_pnl <= -max_loss:
        revoked = True
        reasons.append(f"net PnL ${net_pnl:+.2f} <= -${max_loss:.2f} mandate cap")
    if consec_losses >= max_consec:
        revoked = True
        reasons.append(f"{consec_losses} consecutive losses >= {max_consec}")
    if n >= min_pf_trades and (pf is None or pf < min_pf):
        revoked = True
        reasons.append(f"PF {pf if pf is not None else 0.0:.2f} < {min_pf:.2f} over {n} trades")

    status = MandateStatus(
        strategy=strat_key,
        broker=broker_key,
        enabled=True,
        state="REVOKED_TO_SHADOW" if revoked else "ACTIVE",
        revoked=revoked,
        reason="; ".join(reasons) if reasons else "within mandate",
        window_start_utc=start_dt.isoformat(),
        closed_trades=n,
        wins=wins,
        losses=losses,
        net_pnl_usd=net_pnl,
        profit_factor=pf,
        consecutive_losses=consec_losses,
        max_loss_usd=max_loss,
        remaining_loss_budget_usd=round(max(0.0, max_loss + net_pnl), 2),
        max_consecutive_losses=max_consec,
    )
    if use_cache and db is None:
        _mandate_cache[cache_key] = (now_mono, status)
    if revoked:
        logger.warning(
            "MANDATE REVOKED -> SHADOW_ONLY [%s on %s]: %s",
            strat_key, broker_key, status.reason,
        )
    return status


def is_mandate_revoked(
    strategy: str,
    *,
    broker: str = "ctrader",
    db: Any = None,
) -> bool:
    return evaluate_strategy_mandate(strategy, broker=broker, db=db).revoked


def get_mandate_run_cards(db: Any = None) -> List[Dict[str, Any]]:
    tracked = (
        "DONCHIAN_H1_BREAKOUT",
        "SLINGSHOT_PULLBACK_REENTRY",
        "TSMOM_LS_VOL",
        "MACRO_EVENT_POST_REACTION",
        "STRADDLE_VOLATILITY_BRACKET",
        "FADE_OVEREXTENSION",
    )
    return [
        evaluate_strategy_mandate(s, broker="ctrader", db=db, use_cache=False).to_dict()
        for s in tracked
    ]

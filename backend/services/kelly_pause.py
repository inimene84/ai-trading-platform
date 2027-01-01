"""Rolling 1/4-Kelly pause guard for cTrader demo strategies.

Tracks each strategy's last KELLY_WINDOW (default 30) closed cTrader demo
trades opened AFTER KELLY_START_UTC (deploy timestamp), deduplicated by
broker_position_id.

Warm-up: no pause until at least KELLY_MIN_TRADES (default 20) post-deploy
closed trades exist for that strategy.

After warm-up, computes full Kelly k_full = p - (1 - p) / b where
p = wins / n and b = avg_win / avg_loss, and quarter_kelly = 0.25 * k_full.
If quarter_kelly <= 0 the strategy is paused to shadow-only (signals logged,
no orders sent) until its rolling window recovers above 0.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

_CACHE_TTL_SEC = 30.0
_kelly_cache: Dict[Tuple[str, str], Tuple[float, "KellyPauseStatus"]] = {}
_PROCESS_START_UTC = datetime.now(timezone.utc)

DEFAULT_KELLY_STRATEGIES = (
    "DONCHIAN_H1_BREAKOUT",
    "SLINGSHOT_PULLBACK_REENTRY",
    "TSMOM_LS_VOL",
)


def _truthy(raw: Optional[str], default: bool = False) -> bool:
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)) or default)
    except (TypeError, ValueError):
        return default


def kelly_pause_enabled() -> bool:
    return _truthy(os.getenv("KELLY_PAUSE_ENABLED"), False)


def kelly_tracked_strategies() -> Set[str]:
    raw = os.getenv("KELLY_STRATEGIES")
    if raw is None or not raw.strip():
        return set(DEFAULT_KELLY_STRATEGIES)
    return {s.strip().upper() for s in raw.split(",") if s.strip()}


def _parse_start_utc() -> datetime:
    raw = (os.getenv("KELLY_START_UTC") or "").strip()
    if raw:
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            logger.warning("Invalid KELLY_START_UTC=%r; defaulting to process start UTC", raw)
    return _PROCESS_START_UTC


def clear_kelly_cache() -> None:
    _kelly_cache.clear()


@dataclass(frozen=True)
class KellyPauseStatus:
    strategy: str
    broker: str
    enabled: bool
    tracked: bool
    paused: bool
    state: str
    reason: str
    window_start_utc: str
    window_size: int
    min_trades: int
    closed_trades: int
    wins: int
    losses: int
    win_rate: Optional[float]
    full_kelly: Optional[float]
    quarter_kelly: Optional[float]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "strategy": self.strategy,
            "broker": self.broker,
            "enabled": self.enabled,
            "tracked": self.tracked,
            "paused": self.paused,
            "state": self.state,
            "reason": self.reason,
            "window_start_utc": self.window_start_utc,
            "window_size": self.window_size,
            "min_trades": self.min_trades,
            "closed_trades": self.closed_trades,
            "wins": self.wins,
            "losses": self.losses,
            "win_rate": self.win_rate,
            "full_kelly": self.full_kelly,
            "quarter_kelly": self.quarter_kelly,
        }


def compute_quarter_kelly(pnls: List[float]) -> Tuple[float, float, int, int]:
    """Return (full_kelly, quarter_kelly, wins, losses) over non-empty pnls."""
    n = len(pnls)
    wins = [p for p in pnls if p > 0]
    losses = [-p for p in pnls if p < 0]
    w_count = len(wins)
    l_count = n - w_count
    if n == 0:
        return 0.0, 0.0, 0, 0
    p = w_count / n
    if not wins:
        return -1.0, -0.25, 0, l_count
    if not losses:
        return 1.0, 0.25, w_count, 0
    avg_w = sum(wins) / len(wins)
    avg_l = sum(losses) / len(losses)
    if avg_l <= 1e-12:
        return 1.0, 0.25, w_count, l_count
    b = avg_w / avg_l
    if b <= 1e-12:
        return -1.0, -0.25, w_count, l_count
    k_full = p - (1.0 - p) / b
    return round(k_full, 6), round(0.25 * k_full, 6), w_count, l_count


def evaluate_kelly_pause(
    strategy: str,
    *,
    broker: str = "ctrader",
    db: Any = None,
    use_cache: bool = True,
) -> KellyPauseStatus:
    strat_key = (strategy or "").strip().upper()
    broker_key = (broker or "ctrader").strip().lower()
    window = max(5, _env_int("KELLY_WINDOW", 30))
    min_trades = max(1, _env_int("KELLY_MIN_TRADES", 20))
    start_dt = _parse_start_utc()

    if strat_key.startswith("TSMOM_V2_"):
        return KellyPauseStatus(
            strategy=strat_key, broker=broker_key, enabled=kelly_pause_enabled(), tracked=False,
            paused=False, state="BYPASSED_SMOOTH_RISK",
            reason="TSMOM_V2 uses Method C smooth risk scaling; 30-trade Kelly pause bypassed",
            window_start_utc=start_dt.isoformat(), window_size=window,
            min_trades=min_trades, closed_trades=0, wins=0, losses=0,
            win_rate=None, full_kelly=None, quarter_kelly=None,
        )

    if not kelly_pause_enabled() or not strat_key:
        return KellyPauseStatus(
            strategy=strat_key, broker=broker_key, enabled=False, tracked=False,
            paused=False, state="DISABLED", reason="kelly pause disabled",
            window_start_utc=start_dt.isoformat(), window_size=window,
            min_trades=min_trades, closed_trades=0, wins=0, losses=0,
            win_rate=None, full_kelly=None, quarter_kelly=None,
        )

    tracked = kelly_tracked_strategies()
    if strat_key not in tracked:
        return KellyPauseStatus(
            strategy=strat_key, broker=broker_key, enabled=True, tracked=False,
            paused=False, state="UNTRACKED", reason="strategy not in KELLY_STRATEGIES",
            window_start_utc=start_dt.isoformat(), window_size=window,
            min_trades=min_trades, closed_trades=0, wins=0, losses=0,
            win_rate=None, full_kelly=None, quarter_kelly=None,
        )

    cache_key = (broker_key, strat_key)
    now_mono = time.monotonic()
    if use_cache and db is None:
        hit = _kelly_cache.get(cache_key)
        if hit and (now_mono - hit[0]) < _CACHE_TTL_SEC:
            return hit[1]

    own_db = False
    session = db
    rows = []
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
                Trade.timestamp >= start_naive,
            )
            .order_by(Trade.closed_at.asc(), Trade.id.asc())
        )
        raw_rows = [
            r for r in q.all()
            if str(r.broker or "").lower().startswith(broker_key)
            and not str(r.broker_order_id or "").startswith("sim_ct_")
            and "(simulated)" not in str(r.notes or "").lower()
            and str(r.broker or "").lower() != "ctrader:paper"
        ]
        seen_pos: Set[str] = set()
        deduped = []
        for r in raw_rows:
            pid = str(r.broker_position_id or "").strip()
            key = ("pos:" + pid) if pid else ("id:" + str(r.id))
            if key in seen_pos:
                continue
            seen_pos.add(key)
            deduped.append(r)
        rows = deduped[-window:]
    except Exception as err:
        logger.debug("Kelly pause DB lookup skipped for %s: %s", strat_key, err)
        rows = []
    finally:
        if own_db and session is not None:
            try:
                session.close()
            except Exception:
                pass

    pnls = [float(r.pnl or 0.0) for r in rows]
    n = len(pnls)
    if n < min_trades:
        wins = sum(1 for p in pnls if p > 0)
        losses = n - wins
        status = KellyPauseStatus(
            strategy=strat_key, broker=broker_key, enabled=True, tracked=True,
            paused=False, state="WARMUP",
            reason="warm-up (%d/%d post-deploy closed trades)" % (n, min_trades),
            window_start_utc=start_dt.isoformat(), window_size=window,
            min_trades=min_trades, closed_trades=n, wins=wins, losses=losses,
            win_rate=round(wins / n, 4) if n > 0 else None,
            full_kelly=None, quarter_kelly=None,
        )
    else:
        k_full, k_qtr, wins, losses = compute_quarter_kelly(pnls)
        paused = k_qtr <= 0.0
        status = KellyPauseStatus(
            strategy=strat_key, broker=broker_key, enabled=True, tracked=True,
            paused=paused, state="PAUSED_SHADOW" if paused else "ACTIVE",
            reason=(
                "1/4-Kelly %+.4f <= 0 over last %d trades (W=%d/L=%d)" % (k_qtr, n, wins, losses)
                if paused
                else "1/4-Kelly %+.4f > 0 over last %d trades (W=%d/L=%d)" % (k_qtr, n, wins, losses)
            ),
            window_start_utc=start_dt.isoformat(), window_size=window,
            min_trades=min_trades, closed_trades=n, wins=wins, losses=losses,
            win_rate=round(wins / n, 4), full_kelly=k_full, quarter_kelly=k_qtr,
        )

    if use_cache and db is None:
        _kelly_cache[cache_key] = (now_mono, status)
    if status.paused:
        logger.warning(
            "KELLY PAUSE -> SHADOW_ONLY [%s on %s]: %s",
            strat_key, broker_key, status.reason,
        )
    return status


def is_kelly_paused(strategy: str, *, broker: str = "ctrader", db: Any = None) -> bool:
    return evaluate_kelly_pause(strategy, broker=broker, db=db).paused


def get_kelly_status_cards(db: Any = None) -> List[Dict[str, Any]]:
    return [
        evaluate_kelly_pause(s, broker="ctrader", db=db, use_cache=False).to_dict()
        for s in sorted(kelly_tracked_strategies())
    ]

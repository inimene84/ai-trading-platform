"""
Claude timing strategy (Revelio Trading contest winner) - SHADOW / PAPER ONLY.

Source: https://github.com/Revelio-Trading/ai-trading-contest strategies/claude.py

Three clock/calendar trades on cTrader demo, recorded as shadow candidates only:

    yen_buy     USDJPY  BUY   09:30 -> 09:55 Asia/Tokyo,    settlement days, stop 0.5%
    yen_short   USDJPY  SELL  09:55 -> 10:30 Asia/Tokyo,    settlement days, stop 0.5%
    euro_short  EURUSD  SELL  09:00 -> 13:00 Europe/London, every weekday,   stop 1.0%

Settlement days: the 5th, 10th, 15th, 20th, 25th, 30th (Tokyo date), or the Friday
before when that date falls on a Saturday or Sunday. No holiday or month-end handling
(same as claude.py): a holiday simply has missing bars and fails the bar checks.

Adaptive pause (claude.py "safety switch"): a setup is taken only while the sum of its
last paper results is > 0: last 140 signals for the yen setups, last 500 for euro_short
(both about 2 years). Paper results ignore the stop and are net of contest costs. With
fewer past signals than that the setup is taken. If real bar history is unavailable or
does not cover the window, the setup is "unknown" and no candidate is recorded.

SAFETY: no code path to order placement. This module never imports an order API; it
only reads cTrader trendbars. Candidates go to the shadow recorder only.

Integration (not wired yet): schedule ``claude_timing_service.run_loop`` in main.py
behind CLAUDE_TIMING_ENABLED (default false).
"""

from __future__ import annotations

import asyncio
import bisect
import json
import logging
import math
import os
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

STRATEGY_NAME = "CLAUDE_TIMING"
SHADOW_MARKER = "claude_timing"
TOKYO = ZoneInfo("Asia/Tokyo")
LONDON = ZoneInfo("Europe/London")
UTC = timezone.utc

BAR_SEC = 300
BARS_BEFORE = 12
WARMUP_BARS = 600
SETTLEMENT_DATES = (5, 10, 15, 20, 25, 30)
STOP_QUICK_PCT = 0.5
STOP_SLOW_PCT = 1.0
QUICK_MINUTES = 65
SWITCH = {True: 140, False: 500}  # keyed by settlement_only

PAPER_SPREAD = {"USDJPY": 0.001, "EURUSD": 0.00001}
PAPER_COMMISSION = 3.5 / 100000.0

SIZE_TIMES = 2.26
SIZE = 629.0 * SIZE_TIMES

DEFAULT_RISK_PCT = 0.5
FAR_TP_MULT = 0.10
ENTRY_GRACE_SEC = 120


@dataclass(frozen=True)
class Setup:
    tag: str
    pair: str
    side: int
    clock: str
    entry: Tuple[int, int]
    exit: Tuple[int, int]
    weight: float
    sd_bp: float
    settlement_only: bool

    @property
    def tz(self) -> ZoneInfo:
        return TOKYO if self.clock == "Tokyo" else LONDON

    @property
    def length_min(self) -> int:
        return (self.exit[0] * 60 + self.exit[1]) - (self.entry[0] * 60 + self.entry[1])

    @property
    def stop_pct(self) -> float:
        return STOP_QUICK_PCT if self.length_min <= QUICK_MINUTES else STOP_SLOW_PCT

    @property
    def direction(self) -> str:
        return "BUY" if self.side > 0 else "SELL"

    @property
    def switch_count(self) -> int:
        return SWITCH[self.settlement_only]

    @property
    def contest_size_pct(self) -> float:
        return self.weight * SIZE * 10.0 / self.sd_bp


SETUPS: Tuple[Setup, ...] = (
    Setup("yen_buy", "USDJPY", +1, "Tokyo", (9, 30), (9, 55), 1.0, 8.28, True),
    Setup("yen_short", "USDJPY", -1, "Tokyo", (9, 55), (10, 30), 0.5, 9.89, True),
    Setup("euro_short", "EURUSD", -1, "London", (9, 0), (13, 0), 1.0, 21.98, False),
)
SETUPS_BY_TAG = {s.tag: s for s in SETUPS}


def claude_timing_enabled() -> bool:
    return os.getenv("CLAUDE_TIMING_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")


# ---------------------------------------------------------------- calendar


def settlement_day(d: date) -> bool:
    """claude.py rule: the date is a settlement date, or it is a Friday and the
    next day or the day after is a settlement date."""
    if d.day in SETTLEMENT_DATES:
        return True
    if d.weekday() != 4:
        return False
    return ((d + timedelta(days=1)).day in SETTLEMENT_DATES
            or (d + timedelta(days=2)).day in SETTLEMENT_DATES)


def setup_due_on(setup: Setup, local_day: date) -> bool:
    if local_day.weekday() > 4:
        return False
    return (not setup.settlement_only) or settlement_day(local_day)


def local_dt_utc(local_day: date, hm: Tuple[int, int], tz: ZoneInfo) -> datetime:
    return datetime(local_day.year, local_day.month, local_day.day, hm[0], hm[1], tzinfo=tz).astimezone(UTC)


def entry_exit_utc(setup: Setup, local_day: date) -> Tuple[datetime, datetime]:
    return local_dt_utc(local_day, setup.entry, setup.tz), local_dt_utc(local_day, setup.exit, setup.tz)


def events_for_utc_day(utc_day: date) -> List[Dict[str, Any]]:
    """Entry/exit events on utc_day (UTC), sorted; exits before entries at the same instant."""
    out: List[Dict[str, Any]] = []
    for setup in SETUPS:
        for delta in (-1, 0, 1):
            local_day = utc_day + timedelta(days=delta)
            if not setup_due_on(setup, local_day):
                continue
            e_utc, x_utc = entry_exit_utc(setup, local_day)
            if e_utc.date() == utc_day:
                out.append({"at": e_utc, "kind": "entry", "setup": setup, "local_day": local_day})
            if x_utc.date() == utc_day:
                out.append({"at": x_utc, "kind": "exit", "setup": setup, "local_day": local_day})
    out.sort(key=lambda ev: (ev["at"], 0 if ev["kind"] == "exit" else 1))
    return out


# ---------------------------------------------------------------- bars


def bar_time(bar: Dict[str, Any]) -> Optional[int]:
    v = bar.get("time", bar.get("timestamp", bar.get("open_time")))
    if v is None:
        return None
    try:
        t = float(v)
    except (TypeError, ValueError):
        try:
            dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return int(dt.timestamp())
        except ValueError:
            return None
    if t > 1e12:
        t /= 1000.0
    return int(t)


def real_bars_only(bars: Optional[Iterable[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    by_t: Dict[int, Dict[str, Any]] = {}
    for b in bars or []:
        if not isinstance(b, dict) or b.get("synthetic"):
            continue
        t = bar_time(b)
        if t is None:
            continue
        try:
            row = {"time": t, "open": float(b["open"]), "high": float(b["high"]),
                   "low": float(b["low"]), "close": float(b["close"])}
        except (KeyError, TypeError, ValueError):
            continue
        if not all(math.isfinite(row[k]) and row[k] > 0 for k in ("open", "high", "low", "close")):
            continue
        by_t[t] = row
    return [by_t[t] for t in sorted(by_t)]


class BarIndex:
    def __init__(self, bars: Optional[Sequence[Dict[str, Any]]]) -> None:
        self.bars = real_bars_only(bars)
        self.times = [b["time"] for b in self.bars]

    def __len__(self) -> int:
        return len(self.bars)

    def index_at(self, ts: int) -> Optional[int]:
        i = bisect.bisect_left(self.times, ts)
        return i if i < len(self.times) and self.times[i] == ts else None

    def index_at_or_after(self, ts: int) -> Optional[int]:
        i = bisect.bisect_left(self.times, ts)
        return i if i < len(self.times) else None

    def closed_before(self, ts: int) -> List[Dict[str, Any]]:
        i = bisect.bisect_right(self.times, ts - BAR_SEC)
        return self.bars[:i]


def hour_before_ok(closed: Sequence[Dict[str, Any]], entry_ts: int) -> bool:
    if len(closed) < BARS_BEFORE:
        return False
    want = [entry_ts - BAR_SEC * k for k in range(BARS_BEFORE, 0, -1)]
    return [b["time"] for b in closed[-BARS_BEFORE:]] == want


# ---------------------------------------------------------------- stops / paper


def stop_price(setup: Setup, last_closed_price: float) -> float:
    """claude.py: stop is measured from the last closed price before the entry."""
    pct = setup.stop_pct / 100.0
    return last_closed_price * (1.0 - pct) if setup.side > 0 else last_closed_price * (1.0 + pct)


def paper_cost_bp(pair: str, price: float) -> float:
    if pair == "USDJPY":
        return PAPER_SPREAD[pair] / price * 1e4 + PAPER_COMMISSION * 1e4
    return (PAPER_SPREAD[pair] + PAPER_COMMISSION) / price * 1e4


def paper_result(idx: BarIndex, setup: Setup, local_day: date) -> Tuple[bool, Optional[float]]:
    e_utc, x_utc = entry_exit_utc(setup, local_day)
    e_ts, x_ts = int(e_utc.timestamp()), int(x_utc.timestamp())
    i = idx.index_at(e_ts)
    if i is None or i < WARMUP_BARS:
        return False, None
    if i < BARS_BEFORE or idx.times[i - BARS_BEFORE:i] != [e_ts - BAR_SEC * k for k in range(BARS_BEFORE, 0, -1)]:
        return False, None
    j = idx.index_at_or_after(x_ts)
    if j is None:
        return True, None
    p_in, p_out = idx.bars[i]["open"], idx.bars[j]["open"]
    return True, setup.side * 1e4 * math.log(p_out / p_in) - paper_cost_bp(setup.pair, p_in)


def past_paper_results(idx: BarIndex, setup: Setup, before_day: date) -> List[float]:
    if len(idx) == 0:
        return []
    first = datetime.fromtimestamp(idx.times[0], tz=UTC).astimezone(setup.tz).date() - timedelta(days=1)
    out: List[float] = []
    d = first
    while d < before_day:
        if setup_due_on(setup, d):
            sig, val = paper_result(idx, setup, d)
            if sig and val is None:
                break
            if sig:
                out.append(float(val))  # type: ignore[arg-type]
        d += timedelta(days=1)
    return out


def adaptive_state(results: Sequence[float], setup: Setup, history_complete: bool) -> Dict[str, Any]:
    n = setup.switch_count
    if len(results) < n:
        if not history_complete:
            return {"state": "unknown", "signals": len(results), "needed": n, "sum_bp": None,
                    "reason": "history does not cover the switch window"}
        return {"state": "active", "signals": len(results), "needed": n, "sum_bp": round(sum(results), 2),
                "reason": "fewer past signals than window"}
    s = sum(results[-n:])
    return {"state": "active" if s > 0 else "paused", "signals": len(results), "needed": n,
            "sum_bp": round(s, 2)}


# ---------------------------------------------------------------- shadow adapter

_shadow_recorder: Optional[Callable[..., Any]] = None


def set_shadow_recorder(fn: Optional[Callable[..., Any]]) -> None:
    global _shadow_recorder
    _shadow_recorder = fn


def emit_shadow_candidate(**kwargs: Any) -> Optional[int]:
    """Adapter to backend.services.shadow_strategy_tracker.record_shadow_strategy_candidate."""
    fn = _shadow_recorder
    if fn is None:
        try:
            from backend.services.shadow_strategy_tracker import record_shadow_strategy_candidate as fn
        except Exception as err:
            logger.warning("CLAUDE_TIMING shadow recorder unavailable (%s); candidate not persisted: %s",
                           err, kwargs.get("symbol"))
            return None
    try:
        return fn(**kwargs)
    except Exception as err:
        logger.warning("CLAUDE_TIMING shadow record failed: %s", err)
        return None


# ---------------------------------------------------------------- guards (metadata only)


def guard_metadata(symbol: str) -> Dict[str, Any]:
    meta: Dict[str, Any] = {"mandate_revoked": None, "kelly_paused": None, "block_reason": None}
    try:
        from backend.services.strategy_mandate import is_mandate_revoked
        meta["mandate_revoked"] = bool(is_mandate_revoked(STRATEGY_NAME, broker="ctrader"))
    except Exception as err:
        meta["mandate_error"] = str(err)[:120]
    try:
        from backend.services.kelly_pause import is_kelly_paused
        meta["kelly_paused"] = bool(is_kelly_paused(STRATEGY_NAME, broker="ctrader"))
    except Exception as err:
        meta["kelly_error"] = str(err)[:120]
    try:
        from backend.services.entry_blocklists import entry_block_reason
        try:
            meta["block_reason"] = entry_block_reason(symbol, STRATEGY_NAME, "ctrader")
        except TypeError:
            meta["block_reason"] = entry_block_reason(symbol=symbol, strategy=STRATEGY_NAME, broker="ctrader")
    except Exception as err:
        meta["block_error"] = str(err)[:120]
    return meta


def sizing_metadata(symbol: str, entry: float, stop: float, setup: Setup) -> Dict[str, Any]:
    """0.5%-risk sizing metadata for the shadow row. Never used to place an order."""
    try:
        risk_pct = float(os.getenv("CLAUDE_TIMING_RISK_PCT", str(DEFAULT_RISK_PCT)) or DEFAULT_RISK_PCT)
    except ValueError:
        risk_pct = DEFAULT_RISK_PCT
    equity: Optional[float] = None
    lots: Optional[float] = None
    try:
        from backend.services.ctrader_service import ctrader_service
        info = ctrader_service.get_account_info() or {}
        equity = float(info.get("balance") or info.get("equity") or 0.0) or None
        units_fn = getattr(ctrader_service, "units_per_lot", None)
        units = float(units_fn(symbol)) if callable(units_fn) else 100000.0
        rate_fn = getattr(ctrader_service, "quote_to_usd_rate", None)
        raw = rate_fn(symbol, entry) if callable(rate_fn) else 1.0
        rate = float(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0 else 1.0
        dist = abs(entry - stop)
        if equity and dist > 0 and units > 0:
            lots = (equity * risk_pct / 100.0) / (dist * units * rate)
    except Exception as err:
        logger.debug("CLAUDE_TIMING sizing metadata skipped: %s", err)
    risk_usd = equity * risk_pct / 100.0 if equity else None
    return {"risk_pct": risk_pct, "equity": equity, "lots": round(lots, 4) if lots else None,
            "risk_usd": round(risk_usd, 2) if risk_usd else None,
            "contest_size_pct_of_equity": round(setup.contest_size_pct, 1)}


# ---------------------------------------------------------------- bar history store


class BarHistoryStore:
    """Own on-disk M5 history per pair: a HistData seed plus real cTrader trendbars appended later.

    ctrader_service keeps only the newest ~2000 M5 bars (~7 days) in its cache,
    while the adaptive pause needs about 2 years, so bars are accumulated here.
    """

    def __init__(self, directory: Optional[str] = None) -> None:
        self.dir = Path(directory or os.getenv("CLAUDE_TIMING_STORE_DIR", "/app/data/claude_timing"))

    def path(self, pair: str) -> Path:
        return self.dir / f"{pair}_M5.json"

    def load(self, pair: str) -> List[Dict[str, Any]]:
        p = self.path(pair)
        try:
            if p.exists():
                return real_bars_only(json.loads(p.read_text(encoding="utf-8")))
        except Exception as err:
            logger.warning("CLAUDE_TIMING store load failed for %s: %s", pair, err)
        return []

    def pause_source(self, pair: str) -> str:
        """histdata_seed when the seeded history file is present, else ctrader_live."""
        if (self.dir / f"{pair}_M5.seed.json").exists() and self.path(pair).exists():
            return "histdata_seed"
        return "ctrader_live" if self.path(pair).exists() else "none"

    def merge(self, pair: str, bars: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
        merged = real_bars_only(list(self.load(pair)) + list(bars or []))
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            tmp = self.path(pair).with_suffix(".tmp")
            tmp.write_text(json.dumps(merged, separators=(",", ":")), encoding="utf-8")
            tmp.replace(self.path(pair))
        except Exception as err:
            logger.warning("CLAUDE_TIMING store save failed for %s: %s", pair, err)
        return merged


def fetch_recent_ctrader_m5(pair: str, count: int = 2000) -> List[Dict[str, Any]]:
    """Read-only: latest real M5 bars from the live cTrader connection. Never synthetic."""
    try:
        from backend.services.ctrader_service import ctrader_service
        if getattr(ctrader_service, "_dry_run", True) or not getattr(ctrader_service, "is_connected", False):
            return []
        return real_bars_only(ctrader_service.get_trendbars(pair, "M5", count=count))
    except Exception as err:
        logger.warning("CLAUDE_TIMING trendbar fetch failed for %s: %s", pair, err)
        return []


# ---------------------------------------------------------------- service


@dataclass
class OpenShadow:
    setup_tag: str
    local_day: date
    entry_utc: datetime
    exit_utc: datetime
    entry_price: float
    stop: float
    shadow_id: Optional[int]
    side: int


class ClaudeTimingService:
    def __init__(self, store: Optional[BarHistoryStore] = None,
                 bar_fetcher: Callable[[str], List[Dict[str, Any]]] = fetch_recent_ctrader_m5) -> None:
        self.store = store or BarHistoryStore()
        self.bar_fetcher = bar_fetcher
        self.open: Dict[Tuple[str, date], OpenShadow] = {}
        self.closed: List[Dict[str, Any]] = []
        self._pause_cache: Dict[Tuple[str, date], Dict[str, Any]] = {}
        self._last_refresh: Dict[str, float] = {}

    def refresh_history(self, pair: str) -> List[Dict[str, Any]]:
        fresh = real_bars_only(self.bar_fetcher(pair))
        if fresh:
            return self.store.merge(pair, fresh)
        return self.store.load(pair)

    def pause_status(self, setup: Setup, local_day: date) -> Dict[str, Any]:
        key = (setup.tag, local_day)  # cached per local day
        if key in self._pause_cache:
            return self._pause_cache[key]
        bars = self.store.load(setup.pair)
        idx = BarIndex(bars)
        source = self.store.pause_source(setup.pair)
        if len(idx) == 0:
            res: Dict[str, Any] = {"state": "unknown", "reason": "no bars stored"}
        else:
            results = past_paper_results(idx, setup, local_day)
            span_days = (local_day - datetime.fromtimestamp(idx.times[0], tz=UTC).date()).days
            need_days = 800 if setup.settlement_only else 760
            complete = span_days >= need_days or len(results) >= setup.switch_count
            res = adaptive_state(results, setup, complete)
            last_ts = idx.times[-1]
            last_day = datetime.fromtimestamp(last_ts, tz=UTC).date()
            res["history_last_utc"] = datetime.fromtimestamp(last_ts, tz=UTC).isoformat()
            if (local_day - last_day).days > 4:
                res = dict(res, state="unknown", reason=f"stored bars stale (last {last_day})")
            # Internal gaps (e.g. between the HistData seed end and the first live cTrader bar)
            # mean some signals are missing from the window: report it, keep the computed state.
            gaps = []
            lookback_start = int(datetime(local_day.year, local_day.month, local_day.day, tzinfo=UTC).timestamp()) - need_days * 86400
            prev = None
            for ts in idx.times:
                if prev is not None and ts >= lookback_start and ts - prev > 4 * 86400:
                    gaps.append([datetime.fromtimestamp(prev, tz=UTC).isoformat(),
                                 datetime.fromtimestamp(ts, tz=UTC).isoformat()])
                prev = ts
            if gaps:
                res["history_gaps"] = gaps[:5]
        res["pause_source"] = source
        self._pause_cache[key] = res
        return res

    def on_entry(self, setup: Setup, local_day: date,
                 now_bars: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        bars = now_bars if now_bars is not None else self.refresh_history(setup.pair)
        idx = BarIndex(bars)
        e_utc, x_utc = entry_exit_utc(setup, local_day)
        e_ts = int(e_utc.timestamp())
        info: Dict[str, Any] = {"setup": setup.tag, "day": local_day.isoformat(), "entry_utc": e_utc.isoformat()}
        closed = idx.closed_before(e_ts)
        if len(closed) < WARMUP_BARS:
            info["skipped"] = "warmup_or_no_bars"
            return info
        if not hour_before_ok(closed, e_ts):
            info["skipped"] = "missing_bar_in_hour_before"
            return info
        # Every signal is recorded in shadow, whatever the pause state (active/paused/unknown).
        # The pause state is stored as metadata only.
        pause = self.pause_status(setup, local_day)
        info["adaptive"] = pause
        i = idx.index_at(e_ts)
        last_closed = closed[-1]["close"]
        entry = idx.bars[i]["open"] if i is not None else last_closed
        stop = stop_price(setup, last_closed)
        guards = guard_metadata(setup.pair)
        sizing = sizing_metadata(setup.pair, entry, stop, setup)
        far_tp = entry * (1.0 + FAR_TP_MULT) if setup.side > 0 else entry * (1.0 - FAR_TP_MULT)
        # The shadow resolver ignores the bar stamped == signal time, so stamp 1 s early
        # to include the entry bar. Its timeout fires on the first bar stamped >= signal + hold;
        # aim at the middle of the last bar before the planned exit.
        hold_h = (setup.length_min - 2.5) / 60.0 + 1.0 / 3600.0
        reason = json.dumps({
            "shadow": SHADOW_MARKER, "setup": setup.tag, "planned_exit_utc": x_utc.isoformat(),
            "stop_ref_last_close": last_closed,
            "pause_state": pause.get("state"), "pause_source": pause.get("pause_source"),
            "pause_sum_bp": pause.get("sum_bp"), "pause_signals": pause.get("signals"),
            "history_gaps": pause.get("history_gaps"),
            "guards": guards,
            "sizing": sizing, "mode": "shadow_only",
        }, default=str, separators=(",", ":"))[:500]
        sid = emit_shadow_candidate(
            symbol=setup.pair, strategy=f"{STRATEGY_NAME}_{setup.tag.upper()}", direction=setup.direction,
            entry_price=entry, stop_loss=stop, take_profit=far_tp, broker="ctrader",
            signal_time=e_utc - timedelta(seconds=1), bar_ts=e_ts, size=sizing.get("lots"),
            risk_usd=sizing.get("risk_usd"), reason=reason, timeframe="M5", max_hold_hours=hold_h,
            source="claude_timing_shadow",
        )
        self.open[(setup.tag, local_day)] = OpenShadow(setup.tag, local_day, e_utc, x_utc, entry, stop, sid,
                                                      setup.side)
        info.update({"recorded": sid, "entry": entry, "stop": stop})
        return info

    def on_exit(self, setup: Setup, local_day: date,
                now_bars: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        pos = self.open.pop((setup.tag, local_day), None)
        info: Dict[str, Any] = {"setup": setup.tag, "day": local_day.isoformat(), "kind": "exit"}
        if pos is None:
            info["note"] = "no open shadow trade"
            return info
        bars = now_bars if now_bars is not None else self.refresh_history(setup.pair)
        idx = BarIndex(bars)
        e_ts, x_ts = int(pos.entry_utc.timestamp()), int(pos.exit_utc.timestamp())
        exit_px: Optional[float] = None
        why = "time"
        for b in idx.bars:
            if b["time"] < e_ts or b["time"] >= x_ts:
                continue
            if (pos.side > 0 and b["low"] <= pos.stop) or (pos.side < 0 and b["high"] >= pos.stop):
                exit_px, why = pos.stop, "stop"
                break
        if exit_px is None:
            j = idx.index_at_or_after(x_ts)
            exit_px = idx.bars[j]["open"] if j is not None else None
        if exit_px:
            gross_bp = pos.side * 1e4 * math.log(exit_px / pos.entry_price)
            info.update({"exit": exit_px, "exit_reason": why, "gross_bp": round(gross_bp, 2),
                         "net_bp": round(gross_bp - paper_cost_bp(setup.pair, pos.entry_price), 2)})
        info["shadow_id"] = pos.shadow_id
        self.closed.append(info)
        self._append_ledger(info)
        return info

    def _append_ledger(self, row: Dict[str, Any]) -> None:
        try:
            self.store.dir.mkdir(parents=True, exist_ok=True)
            with (self.store.dir / "claude_timing_ledger.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, default=str) + "\n")
        except Exception as err:
            logger.debug("CLAUDE_TIMING ledger write skipped: %s", err)

    async def run_loop(self, poll_sec: float = 5.0) -> None:
        """Shadow-only scheduler. Does nothing while CLAUDE_TIMING_ENABLED is false."""
        logger.info("CLAUDE_TIMING shadow-only service loaded (enabled=%s)", claude_timing_enabled())
        done: set = set()
        while True:
            try:
                if not claude_timing_enabled():
                    await asyncio.sleep(60.0)
                    continue
                now = datetime.now(UTC)
                for pair in ("USDJPY", "EURUSD"):
                    if time.time() - self._last_refresh.get(pair, 0) > 3600:
                        await asyncio.to_thread(self.refresh_history, pair)
                        self._last_refresh[pair] = time.time()
                for ev in events_for_utc_day(now.date()):
                    key = (ev["setup"].tag, ev["kind"], ev["local_day"])
                    lag = (now - ev["at"]).total_seconds()
                    if key in done or lag < 0:
                        continue
                    done.add(key)
                    if lag > ENTRY_GRACE_SEC:
                        continue
                    fn = self.on_entry if ev["kind"] == "entry" else self.on_exit
                    res = await asyncio.to_thread(fn, ev["setup"], ev["local_day"])
                    logger.info("CLAUDE_TIMING %s %s: %s", ev["kind"], ev["setup"].tag, res)
                if len(done) > 500:
                    done = {k for k in done if k[2] >= now.date() - timedelta(days=2)}
            except asyncio.CancelledError:
                raise
            except Exception as err:
                logger.error("CLAUDE_TIMING loop error: %s", err, exc_info=True)
            await asyncio.sleep(poll_sec)


claude_timing_service = ClaudeTimingService()

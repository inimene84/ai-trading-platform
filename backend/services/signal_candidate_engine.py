"""
Layered Multi-Asset Signal Candidate & Timing Engine
Coordinates market scanning (cTrader & Binance), news/macro correlation,
4 strategy evaluators (Momentum, Fade, Straddle, Slingshot), precision pip-margin
sizing, and timing execution windows (Pre-event, At-release, Post-reaction, Bar-close).
"""

import asyncio
import time
import logging
import os
import uuid
from typing import Dict, Any, List, Optional, Set
from datetime import datetime, timezone

from backend.services.ctrader_crypto import (
    accepted_ctrader_crypto_symbols,
    broker_for_scan_symbol,
    ctrader_crypto_enabled,
    ctrader_crypto_orders_allowed,
    is_ic_crypto_symbol,
    map_to_ic_crypto,
    max_spread_pips_for_symbol,
)
from backend.services.ctrader_service import CTraderService, ctrader_service
from backend.services.ctrader_trade_sync import (
    persist_ctrader_execution,
    count_open_ctrader_db_trades,
    open_ctrader_db_symbols,
    open_ctrader_db_positions,
    try_open_ctrader_db_positions,
)
from backend.services.unified_trading import UnifiedTrading, UnifiedOrder, OrderSide, OrderType
from backend.services.binance_futures_service import binance_futures_broker
from backend.services.binance_market_data import binance_market_data
from backend.services.multi_asset_bars import classify_symbol, tf_to_binance_interval
from backend.services.trading_mode import live_ctrader_orders_allowed
from backend.services.symbol_aliases import same_crypto_perp_leg
from backend.services.position_caps import live_binance_position_count
from backend.services.market_hours import evaluate_entry_cutoff, is_venue_open
from backend.services.funding_filter import (
    apply_size_mult,
    evaluate_funding_filter,
    fetch_funding_rate,
)
from backend.services.portfolio_risk_manager import (
    evaluate_entry,
    is_shadow_strategy,
    positions_from_objects,
)

from backend.services.entry_blocklists import ctrader_metals_enabled, entry_block_reason
logger = logging.getLogger(__name__)

# Broker rejects that will fail identically on every retry of the same order.
PERMANENT_REJECT_MARKERS = (
    "INVALID_REQUEST",
    "INVALID PRECISION",
    "TRADING_BAD_STOPS",
    "TRADING_BAD_VOLUME",
    "STOP LOSS TOO CLOSE TO ENTRY TO ENCODE",
)


def is_permanent_broker_reject(text: str) -> bool:
    up = str(text or "").upper()
    return any(marker in up for marker in PERMANENT_REJECT_MARKERS)


def signal_reject_cooldown_sec() -> int:
    """Per-candidate pause after a permanent reject (SIGNAL_REJECT_COOLDOWN_SEC, default 900)."""
    try:
        return max(0, int(float(os.getenv("SIGNAL_REJECT_COOLDOWN_SEC", "900") or 900)))
    except (TypeError, ValueError):
        return 900


class TimingMode:
    PRE_EVENT = "PRE_EVENT"
    AT_RELEASE = "AT_RELEASE"
    POST_REACTION = "POST_REACTION"
    BAR_CLOSE = "BAR_CLOSE"


class CandidateStatus:
    PENDING = "PENDING"
    READY = "READY"
    EXECUTED = "EXECUTED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"


TERMINAL_CANDIDATE_STATUSES = frozenset({
    CandidateStatus.EXECUTED,
    CandidateStatus.EXPIRED,
    CandidateStatus.CANCELLED,
})
CANDIDATE_TTL_SECONDS = 24 * 3600
# News must not re-arm a setup that already filled while the EXECUTED row
# is still in memory (same 24h TTL). Missing timestamps fail closed.
RECENT_EXECUTED_REARM_SECONDS = CANDIDATE_TTL_SECONDS
EQUITY_FALLBACK_USD = 10000.0
LIVE_CANDIDATE_STATUSES = frozenset({
    CandidateStatus.PENDING,
    CandidateStatus.READY,
})


class SignalCandidateEngine:
    def __init__(self):
        self.candidates: Dict[str, Dict[str, Any]] = {}
        self._equity_cache: Dict[str, float] = {}
        self.timing_config: Dict[str, Any] = {
            "pre_event_window_min": 15,       # Minutes before release to evaluate pre-event
            "at_release_window_sec": 45,      # Max seconds for at-release before moving to post
            "post_reaction_delay_min": 2,     # Wait X mins after release to enter post-reaction
            "post_reaction_window_min": 10,   # Window duration for post-reaction entries
            "max_spread_pips": 2.0,           # Max allowable spread in pips for FX
            "max_slippage_pips": 1.5,         # Max slippage tolerance
            "default_risk_pct": float(os.getenv("DEFAULT_RISK_PCT", "0.5")),  # Risk % per trade
            # Logged fallback only — live sizing uses broker equity via _resolve_equity().
            "account_equity_override": EQUITY_FALLBACK_USD,
            "strategies_enabled": {
                "momentum": True,
                "fade": True,
                "straddle": True,
                "slingshot": True,
            },
        }
        self.execution_config: Dict[str, Any] = {
            "forex_only": os.getenv("CTRADER_FOREX_ONLY", "false").lower() == "true",
            "max_open_ctrader_positions": int(
                os.getenv("CTRADER_MAX_OPEN_POSITIONS")
                or os.getenv("MAX_CTRADER_POSITIONS")
                or "10"
            ),
            "max_ready_per_poll": int(os.getenv("CTRADER_MAX_READY_PER_POLL", "10")),
            "max_ctrader_lots": float(os.getenv("CTRADER_MAX_LOTS", "0.10")),
            "max_metal_lots": float(os.getenv("CTRADER_MAX_METAL_LOTS", "0.01")),
            "one_position_per_symbol": os.getenv("CTRADER_ONE_POSITION_PER_SYMBOL", "true").lower() == "true",
            "include_metals": ctrader_metals_enabled(),
            "max_same_base": int(os.getenv("CTRADER_MAX_SAME_BASE", "2")),
            "max_currency_exposure": int(os.getenv("CTRADER_MAX_CURRENCY_EXPOSURE", "2")),
            "max_candidates": int(os.getenv("CTRADER_MAX_CANDIDATES", "200")),
            "max_binance_positions": min(
                n
                for n in (
                    int(os.getenv("MAX_BINANCE_POSITIONS", "10") or 10),
                    int(os.getenv("BINANCE_MAX_OPEN_POSITIONS", "0") or 0) or 10**9,
                    int(os.getenv("MAX_POSITIONS", "0") or 0) or 10**9,
                    int(os.getenv("MAX_OPEN_POSITIONS", "0") or 0) or 10**9,
                )
                if n > 0
            ),
            # Portfolio risk budget per broker book: sum of risk_usd across live
            # (PENDING/READY) candidates plus the incoming trade may not exceed
            # this % of account equity. 12 READY x 0.5% used to stack to ~6%.
            "max_portfolio_risk_pct": float(os.getenv("MAX_PORTFOLIO_RISK_PCT", "3.0")),
        }
        self._symbol_cooldowns: Dict[str, float] = {}
        self._venue_closed_until: Dict[str, float] = {}
        self.cooldown_duration_sec: int = int(os.getenv("SYMBOL_COOLDOWN_MINUTES", "45")) * 60
        self.momentum_min_adx: float = float(os.getenv("MOMENTUM_MIN_ADX", "22.0"))

        # High-impact calendar currencies map to the liquid FX pair, never gold.
        # NZD OCR / AUD GDP used to become XAUUSD SELL and n8n retried forever.
        self.MACRO_CURRENCY_PAIRS: Dict[str, str] = {
            "USD": "EURUSD",
            "EUR": "EURUSD",
            "GBP": "GBPUSD",
            "JPY": "USDJPY",
            "AUD": "AUDUSD",
            "NZD": "NZDUSD",
            "CAD": "USDCAD",
            "CHF": "USDCHF",
        }

    @classmethod
    def _cooldown_key(cls, symbol: Any) -> str:
        """Canonical instrument key so aliases (e.g. BTCUSDT/BTCUSD) share one cooldown."""
        return cls._ctrader_instrument_key(symbol)

    def set_symbol_cooldown(self, symbol: str, duration_sec: Optional[int] = None) -> None:
        """Lock out a symbol from opening new positions after a stop-out or adverse exit."""
        duration = duration_sec if duration_sec is not None else self.cooldown_duration_sec
        expiry = time.time() + max(0, duration)
        raw_sym = str(symbol or "").upper()
        sym = self._cooldown_key(raw_sym)
        self._symbol_cooldowns[sym] = expiry
        label = sym if sym == raw_sym else f"{raw_sym} -> {sym}"
        logger.info(
            f"[{label}] Cooldown activated until "
            f"{datetime.fromtimestamp(expiry, tz=timezone.utc).isoformat()} ({duration/60:.1f}m)"
        )

    def is_symbol_cooling_down(self, symbol: str) -> bool:
        sym = self._cooldown_key(symbol)
        expiry = self._symbol_cooldowns.get(sym)
        if not expiry:
            return False
        if time.time() < expiry:
            return True
        self._symbol_cooldowns.pop(sym, None)
        return False

    # ── P1: FX pre-execution timing gate ────────────────────────────────────
    # FX entries historically bypassed every quality gate the DecisionEngine
    # path enforces (Kronos veto, heuristic timing) — measured live win rate
    # on 2026-09-08 was 20%. FX_KRONOS_GATE=enforce (default) blocks trades
    # when Kronos predicts opposite/neutral; =shadow logs vetoes without blocking; =off disables.
    @staticmethod
    def _fx_gate_mode() -> str:
        return os.getenv("FX_KRONOS_GATE", "enforce").strip().lower()

    @staticmethod
    def _fade_h1_filter_enabled() -> bool:
        return os.getenv("FADE_H1_FILTER_ENABLED", "true").strip().lower() == "true"

    async def _fx_timing_gate(
        self,
        symbol: str,
        direction: str,
        confidence: float,
        bars: List[Dict[str, Any]],
    ):
        from backend.services.kronos_gate import apply_pre_execution_gate
        from backend.services import kronos_service

        gate_bars = bars
        try:
            # cTrader trendbars carry epoch `time`; give kronos an ISO date so
            # its (symbol, interval, last_bar_date) dedupe key rotates per bar.
            gate_bars = [
                ({**b, "date": datetime.fromtimestamp(float(b["time"]), tz=timezone.utc).isoformat()}
                 if isinstance(b, dict) and b.get("time") and not b.get("date") else b)
                for b in bars
            ]
        except Exception:
            gate_bars = bars

        kronos_result: Dict[str, Any] = {}
        try:
            kronos_result = await kronos_service.predict(gate_bars, symbol, interval="m5")
        except Exception as err:
            logger.debug(f"FX gate: kronos predict failed for {symbol}: {err}")

        return apply_pre_execution_gate(
            strategy_signal=direction,
            strategy_confidence=confidence,
            kronos_result=kronos_result,
            bars=gate_bars,
            shadow_mode=(self._fx_gate_mode() != "enforce"),
            symbol=symbol,
        )

    def _is_ctrader_forex_candidate(self, cand: Dict[str, Any]) -> bool:
        if cand.get("broker") != "ctrader":
            return False
        asset = classify_symbol(str(cand.get("symbol", "")))
        if asset == "forex":
            return True
        if asset == "metal" and self.execution_config.get("include_metals"):
            return True
        # n8n polls ready-for-execution with forex_only=true. Demo IC crypto
        # CFDs must still execute when the add-on is on; live / flag-off stay out.
        if (
            asset == "crypto"
            and ctrader_crypto_orders_allowed()
            and map_to_ic_crypto(str(cand.get("symbol", "")))
        ):
            return True
        return False

    def _open_ctrader_position_count(self) -> int:
        """Max of broker opens and DB opens so paper/sim fills cannot bypass the cap."""
        broker_n = 0
        try:
            st = ctrader_service.status()
            if st.get("connected"):
                broker_n = int(st.get("open_positions") or 0)
            else:
                broker_n = len(ctrader_service.get_positions() or [])
        except Exception as err:
            logger.warning(f"Could not read cTrader open positions: {err}")
            broker_n = 0
        db_n = 0
        try:
            db_n = int(count_open_ctrader_db_trades() or 0)
        except Exception as err:
            logger.warning(f"Could not read cTrader DB open positions: {err}")
        return max(broker_n, db_n)

    def _open_ctrader_symbols(self) -> Set[str]:
        """Union of broker + DB open symbols so one-per-symbol works in paper/sim."""
        syms: Set[str] = set()
        try:
            for p in (ctrader_service.get_positions() or []):
                if p.get("symbol"):
                    syms.add(str(p.get("symbol")).upper())
        except Exception as err:
            logger.warning(f"Could not read cTrader open symbols: {err}")
        try:
            syms |= {s.upper() for s in (open_ctrader_db_symbols() or set()) if s}
        except Exception as err:
            logger.warning(f"Could not read cTrader DB open symbols: {err}")
        return syms

    @staticmethod
    def _symbol_base(symbol: str) -> str:
        sym = str(symbol or "").upper()
        return sym[:3] if len(sym) >= 6 else sym

    def _try_open_binance_positions(self) -> Optional[List[Dict[str, Any]]]:
        """Open Binance futures positions. None means the book could not be read."""
        try:
            return list(binance_futures_broker.get_positions(raise_on_error=True) or [])
        except Exception as err:
            logger.warning(f"Could not read Binance open positions: {err}")
            return None

    def _open_binance_positions(self) -> List[Dict[str, Any]]:
        """Open Binance futures positions; empty list on API errors (legacy)."""
        found = self._try_open_binance_positions()
        return found if found is not None else []

    def _open_binance_symbols(self) -> Set[str]:
        return {
            str(p.get("symbol") or "").upper()
            for p in self._open_binance_positions()
            if p.get("symbol")
        }

    @staticmethod
    def _normalize_direction(direction: Optional[str]) -> str:
        side = str(direction or "").upper()
        if side in ("BUY", "LONG"):
            return "BUY"
        if side in ("SELL", "SHORT"):
            return "SELL"
        return side

    @staticmethod
    def _log_safe(value: Any) -> str:
        """Strip CR/LF so untrusted symbol/reason text cannot split log lines."""
        return str(value if value is not None else "").replace("\r", "").replace("\n", "")[:64]

    # ── cTrader FX side invert ──────────────────────────────────────────────
    # IC demo book (Sep 11–24, n=55 closed): ~18% win rate / −$121 vs ~73% /
    # +$121 if every side were flipped. MOMENTUM_TREND_PULSE dominated.
    # BUY=1 / SELL=2 on Spotware is conventional — any flip is strategy
    # polarity, not a protocol mapping bug. Keep it opt-in until the edge is
    # re-measured on a fresh closed book. Binance is never affected.
    @staticmethod
    def _ctrader_invert_side_enabled() -> bool:
        return os.getenv("CTRADER_INVERT_SIDE", "false").strip().lower() in ("1", "true", "yes", "on")

    @staticmethod
    def invert_trade_side(direction: Optional[str]) -> str:
        side = SignalCandidateEngine._normalize_direction(direction)
        if side == "BUY":
            return "SELL"
        if side == "SELL":
            return "BUY"
        return side

    @staticmethod
    def mirror_price_around_entry(
        entry: Optional[float],
        level: Optional[float],
        digits: int = 5,
    ) -> Optional[float]:
        """Reflect a protective level through entry so SL/TP swap sides with the trade."""
        if entry is None or level is None:
            return level
        return round((2.0 * float(entry)) - float(level), digits)

    @classmethod
    def invert_side_and_protection(
        cls,
        direction: Optional[str],
        entry: Optional[float],
        stop_loss: Optional[float],
        take_profit: Optional[float],
        *,
        digits: int = 5,
    ) -> tuple[str, Optional[float], Optional[float]]:
        """Flip BUY↔SELL and mirror SL/TP around entry (stop stays on the loss side)."""
        return (
            cls.invert_trade_side(direction),
            cls.mirror_price_around_entry(entry, stop_loss, digits),
            cls.mirror_price_around_entry(entry, take_profit, digits),
        )

    def _should_invert_ctrader_fx_side(self, broker: str, symbol: str) -> bool:
        if not self._ctrader_invert_side_enabled():
            return False
        if str(broker or "").lower() != "ctrader":
            return False
        return classify_symbol(str(symbol or "")) == "forex"

    def apply_ctrader_fx_side_invert(
        self,
        symbol: str,
        signal: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """Invert a cTrader FX signal in place and re-clamp SL/TP for the new side.

        Returns the mutated signal, or None when post-invert geometry is rejected.
        Idempotent when ``side_inverted`` is already set.
        """
        if signal.get("side_inverted"):
            return signal
        original = self._normalize_direction(signal.get("direction"))
        entry = signal.get("entry_price")
        if entry is None:
            logger.info(
                "[%s] cTrader FX invert skipped: missing entry, refusing unmirrored flip",
                self._log_safe(symbol),
            )
            return None
        digits = CTraderService.digits_for(symbol)
        flipped, sl, tp = self.invert_side_and_protection(
            original,
            entry,
            signal.get("stop_loss"),
            signal.get("take_profit"),
            digits=digits,
        )
        if flipped == original:
            return signal
        natural_sl, natural_tp = sl, tp
        if entry is not None:
            sl, tp = CTraderService.clamp_protective_prices(
                symbol, float(entry), sl, tp, direction=flipped,
            )
            validated = CTraderService.validate_protective_geometry(
                symbol,
                float(entry),
                natural_sl,
                natural_tp,
                sl,
                tp,
                direction=flipped,
            )
            if validated is None:
                logger.info(
                    "[%s] cTrader FX invert veto: post-invert geometry rejected "
                    "(%s → %s)",
                    self._log_safe(symbol),
                    self._log_safe(original),
                    self._log_safe(flipped),
                )
                return None
            sl, tp = validated
        signal["direction"] = flipped
        signal["stop_loss"] = sl
        signal["take_profit"] = tp
        signal["original_direction"] = original
        signal["side_inverted"] = True
        reason = str(signal.get("reason") or "").rstrip()
        tag = f"[cTrader FX side inverted {original}→{flipped}; CTRADER_INVERT_SIDE=true]"
        signal["reason"] = f"{reason} {tag}".strip() if reason else tag
        logger.info(
            "[%s] cTrader FX side invert %s → %s sl=%s tp=%s (entry=%s)",
            self._log_safe(symbol),
            self._log_safe(original),
            self._log_safe(flipped),
            sl,
            tp,
            entry,
        )
        return signal

    def _ensure_ctrader_fx_side_invert(self, cand: Dict[str, Any]) -> bool:
        """Apply invert to a live candidate once. False = skip (geometry veto)."""
        if not self._should_invert_ctrader_fx_side(
            str(cand.get("broker") or ""), str(cand.get("symbol") or "")
        ):
            return True
        if cand.get("side_inverted"):
            return True
        updated = self.apply_ctrader_fx_side_invert(str(cand.get("symbol") or ""), cand)
        if updated is None:
            return False
        entry = cand.get("entry_price")
        sl = cand.get("stop_loss")
        if entry and sl:
            cand["sizing"] = self._calculate_size(
                str(cand.get("symbol") or ""),
                float(entry),
                float(sl),
                "ctrader",
            )
        return True

    def _open_position_keys(self, broker: str) -> Optional[Set[tuple]]:
        """(symbol, BUY/SELL) pairs currently open, or None if the book is unreadable."""
        keys: Set[tuple] = set()
        if broker == "binance_futures":
            positions = self._try_open_binance_positions()
            if positions is None:
                return None
            for pos in positions:
                sym = str(pos.get("symbol") or "").upper()
                side = self._normalize_direction(pos.get("direction") or pos.get("side"))
                if sym and side:
                    keys.add((sym, side))
            return keys

        try:
            status: Dict[str, Any] = {}
            try:
                status = ctrader_service.status() or {}
            except Exception:
                status = {}
            positions = list(ctrader_service.get_positions() or [])
            connected = bool(status.get("connected"))
            reported_n = int(status.get("open_positions") or 0)
            if connected and reported_n > 0 and not positions:
                logger.warning(
                    "cTrader reports %s open positions but the cache is empty — "
                    "treating the book as unknown",
                    reported_n,
                )
                return None
            for pos in positions:
                sym = str(pos.get("symbol") or "").upper()
                side = self._normalize_direction(pos.get("direction") or pos.get("side"))
                if sym and side:
                    keys.add((sym, side))
        except Exception as err:
            logger.warning(f"Could not read cTrader open position sides: {err}")
            return None
        try:
            db_rows = try_open_ctrader_db_positions()
        except Exception as err:
            logger.warning(f"Could not read cTrader DB open position sides: {err}")
            db_rows = None
        if db_rows is None:
            # Empty broker cache plus an unread DB is not a flat book.
            if not keys:
                return None
            return keys
        for row in db_rows:
            sym = str(row.get("symbol") or "").upper()
            side = self._normalize_direction(row.get("direction") or row.get("side"))
            if sym and side:
                keys.add((sym, side))
        return keys

    def _has_open_position(self, broker: str, symbol: str, direction: str) -> bool:
        """True when the side is open, or when the book cannot be verified.

        USDT/USDC perps are one leg: BTCUSDC BUY matches a live BTCUSDT BUY.
        """
        key = (str(symbol or "").upper(), self._normalize_direction(direction))
        if not key[0] or not key[1]:
            return False
        keys = self._open_position_keys(broker)
        if keys is None:
            return True
        if key in keys:
            return True
        cand_inst = self._ctrader_instrument_key(key[0]) if broker == "ctrader" else ""
        return any(
            kside == key[1]
            and (
                same_crypto_perp_leg(ksym, key[0])
                or (broker == "ctrader" and self._ctrader_instrument_key(ksym) == cand_inst)
            )
            for ksym, kside in keys
        )

    def _has_live_strategy_twin(self, symbol: str, strategy: str, direction: str) -> bool:
        sym = str(symbol or "").upper()
        side = self._normalize_direction(direction)
        return any(
            same_crypto_perp_leg(str(c.get("symbol") or ""), sym)
            and c.get("strategy") == strategy
            and self._normalize_direction(c.get("direction")) == side
            and c.get("status") in LIVE_CANDIDATE_STATUSES
            for c in self.candidates.values()
        )

    def _has_live_same_direction_candidate(self, symbol: str, direction: str) -> bool:
        """PENDING/READY on the same symbol+direction, any strategy."""
        sym = str(symbol or "").upper()
        side = self._normalize_direction(direction)
        return any(
            same_crypto_perp_leg(str(c.get("symbol") or ""), sym)
            and self._normalize_direction(c.get("direction")) == side
            and c.get("status") in LIVE_CANDIDATE_STATUSES
            for c in self.candidates.values()
        )

    def _executed_twin_closed_in_profit(self, cand: Dict[str, Any]) -> bool:
        """True if an EXECUTED candidate's corresponding trade closed with pnl >= 0 (profit or break-even)."""
        raw_pnl = cand.get("closed_pnl")
        if raw_pnl is None:
            raw_pnl = cand.get("pnl")
        if raw_pnl is not None:
            try:
                return float(raw_pnl) >= 0.0
            except (TypeError, ValueError):
                pass
        order_id = (cand.get("execution_result") or {}).get("order_id")
        if not order_id:
            return False
        db = None
        try:
            from backend.database.connection import SessionLocal
            from backend.database.models import Trade

            db = SessionLocal()
            row = (
                db.query(Trade)
                .filter(Trade.broker_order_id == str(order_id))
                .order_by(Trade.id.desc())
                .first()
            )
            if (
                row is not None
                and str(row.status or "").lower() == "closed"
                and row.pnl is not None
                and float(row.pnl) >= 0.0
            ):
                return True
        except Exception:
            return False
        finally:
            if db is not None:
                try:
                    db.close()
                except Exception:
                    pass
        return False

    def _has_recent_executed_twin(
        self,
        symbol: str,
        strategy: str,
        direction: str,
        now_ts: Optional[int] = None,
        *,
        match_strategy: bool = True,
    ) -> bool:
        """True when a recent EXECUTED twin still sits in memory.

        Missing timestamps fail closed — a filled twin with no clock must not
        be treated as stale enough to re-arm. When match_strategy is False,
        any strategy on the same symbol+direction counts (stops cross-strategy
        re-arm after a fill). A twin that already closed in profit or break-even (pnl >= 0)
        does not block same-direction re-arm.
        """
        now = int(now_ts if now_ts is not None else time.time())
        sym = str(symbol or "").upper()
        side = self._normalize_direction(direction)
        for cand in self.candidates.values():
            if cand.get("status") != CandidateStatus.EXECUTED:
                continue
            if not same_crypto_perp_leg(str(cand.get("symbol") or ""), sym):
                continue
            if match_strategy and cand.get("strategy") != strategy:
                continue
            if self._normalize_direction(cand.get("direction")) != side:
                continue
            epoch = self._candidate_epoch(cand)
            if epoch is None:
                return True
            if now - epoch < RECENT_EXECUTED_REARM_SECONDS:
                if self._executed_twin_closed_in_profit(cand):
                    continue
                return True
        return False

    def _live_committed_risk_usd(
        self,
        broker: str,
        *,
        exclude_id: Optional[str] = None,
    ) -> float:
        return sum(
            float((c.get("sizing") or {}).get("risk_usd") or 0.0)
            for c in self.candidates.values()
            if c.get("id") != exclude_id
            and c.get("status") in LIVE_CANDIDATE_STATUSES
            and c.get("broker") == broker
        )

    def _portfolio_risk_breach(
        self,
        broker: str,
        new_risk_usd: float,
        *,
        exclude_id: Optional[str] = None,
    ) -> Optional[str]:
        """Reason string when live book + incoming risk exceeds the budget."""
        max_risk_pct = float(self.execution_config.get("max_portfolio_risk_pct") or 0)
        if max_risk_pct <= 0:
            return None
        equity = self._resolve_equity(str(broker or ""))
        if equity <= 0:
            return None
        committed = self._live_committed_risk_usd(broker, exclude_id=exclude_id)
        budget = equity * max_risk_pct / 100.0
        incoming = float(new_risk_usd or 0.0)
        if committed + incoming > budget:
            return (
                f"Portfolio risk budget exceeded for {broker}: "
                f"committed ${committed:.2f} + new ${incoming:.2f} > "
                f"{max_risk_pct}% of ${equity:.2f} equity (${budget:.2f})."
            )
        return None

    def _portfolio_risk_manager_breach(self, cand: Dict[str, Any]) -> Optional[str]:
        """Deterministic PortfolioRiskManager gate (cluster / DD / funding / shadow)."""
        sizing = cand.get("sizing") or {}
        proposed = float(sizing.get("notional") or 0.0)
        if proposed <= 0:
            qty = float(sizing.get("quantity") or sizing.get("lots") or 0.0)
            px = float(cand.get("entry_price") or 0.0)
            proposed = abs(qty * px)
        broker = str(cand.get("broker") or "")
        equity = self._resolve_equity(broker)
        open_pos = []
        if broker == "binance_futures":
            found = self._try_open_binance_positions()
            if found is None:
                return "PORTFOLIO_RISK — could not read Binance positions (fail-closed)"
            open_pos = positions_from_objects(found)
        verdict = evaluate_entry(
            symbol=str(cand.get("symbol") or ""),
            side=str(cand.get("direction") or ""),
            equity=equity,
            proposed_notional=proposed,
            open_positions=open_pos,
            funding_rate=(cand.get("funding_filter") or {}).get("funding_rate"),
            strategy=str(cand.get("strategy") or ""),
            timeframe=str(cand.get("timeframe") or cand.get("tf") or ""),
        )
        if not verdict.allow:
            return f"PORTFOLIO_RISK — {'; '.join(verdict.reasons)}"
        if proposed > 0 and 0 < verdict.sized_notional < proposed and cand.get("sizing"):
            cand["sizing"] = apply_size_mult(cand["sizing"], verdict.sized_notional / proposed)
        return None

    def _binance_position_cap_breach(self, symbol: str) -> Optional[str]:
        """One-per-symbol and max-positions caps for the Binance book."""
        open_binance = self._try_open_binance_positions()
        if open_binance is None:
            return "Could not read Binance positions — refusing."
        cand_sym = str(symbol or "").upper()
        if self.execution_config.get("one_position_per_symbol"):
            open_syms = {
                str(p.get("symbol") or "").upper()
                for p in open_binance
                if p.get("symbol")
            }
            hit = next((s for s in open_syms if same_crypto_perp_leg(cand_sym, s)), None)
            if cand_sym and hit:
                return (
                    f"Already have an open Binance position in {hit} "
                    f"(same perp leg as {cand_sym})."
                )
        max_binance = int(self.execution_config.get("max_binance_positions") or 0)
        live_count = live_binance_position_count(open_binance)
        observed = max(len(open_binance), live_count)
        if max_binance > 0 and observed >= max_binance:
            return f"Max open Binance positions reached ({observed}/{max_binance})."
        return None

    def _refuse_new_candidate_reason(
        self,
        *,
        symbol: str,
        broker: str,
        strategy: str,
        direction: str,
        risk_usd: float = 0.0,
        check_recent_executed: bool = False,
    ) -> Optional[str]:
        """Scan-time admission control. Returns a skip reason or None.

        Does not loosen any execute-time cap — those still re-check.
        """
        if self._has_live_strategy_twin(symbol, strategy, direction):
            return (
                f"live {strategy} {self._normalize_direction(direction)} "
                f"candidate already armed"
            )
        if self._has_live_same_direction_candidate(symbol, direction):
            return (
                f"live {self._normalize_direction(direction)} candidate already "
                f"armed for {str(symbol or '').upper()} (any strategy)"
            )
        if check_recent_executed and self._has_recent_executed_twin(
            symbol, strategy, direction, match_strategy=False
        ):
            return (
                f"recently executed {self._normalize_direction(direction)} "
                f"twin — refusing re-arm"
            )
        if self._has_open_position(broker, symbol, direction):
            return (
                f"open {broker} position already exists for "
                f"{str(symbol or '').upper()} {self._normalize_direction(direction)}"
            )
        risk_block = self._portfolio_risk_breach(broker, risk_usd)
        if risk_block:
            return risk_block
        if broker == "binance_futures":
            return self._binance_position_cap_breach(symbol)
        return None

    def cancel_candidate(self, candidate_id: str, reason: str = "admin cancel") -> bool:
        """Mark a live candidate CANCELLED. Does not touch broker positions."""
        cand = self.candidates.get(candidate_id)
        if not cand:
            return False
        if cand.get("status") not in LIVE_CANDIDATE_STATUSES:
            return False
        cand["status"] = CandidateStatus.CANCELLED
        cand["cancel_reason"] = reason
        cand["cancelled_at"] = datetime.now(timezone.utc).isoformat()
        return True

    def cancel_live_same_direction(
        self,
        symbol: str,
        direction: str,
        *,
        reason: str = "duplicate of open position",
    ) -> List[str]:
        """Cancel PENDING/READY rows that stack on an open symbol+direction."""
        cancelled: List[str] = []
        sym = str(symbol or "").upper()
        side = self._normalize_direction(direction)
        for cid, cand in list(self.candidates.items()):
            if cand.get("status") not in LIVE_CANDIDATE_STATUSES:
                continue
            if not same_crypto_perp_leg(str(cand.get("symbol") or ""), sym):
                continue
            if self._normalize_direction(cand.get("direction")) != side:
                continue
            cand["status"] = CandidateStatus.CANCELLED
            cand["cancel_reason"] = reason
            cand["cancelled_at"] = datetime.now(timezone.utc).isoformat()
            cancelled.append(cid)
        return cancelled

    def _open_ctrader_base_counts(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for sym in self._open_ctrader_symbols():
            base = self._symbol_base(sym)
            if base:
                counts[base] = counts.get(base, 0) + 1
        return counts

    def _open_ctrader_currency_exposure(self) -> Dict[str, float]:
        """Net signed currency exposure across open cTrader positions.

        BUY EURUSD = long EUR / short USD. Broker positions win on symbol
        conflicts; DB rows cover paper/sim fills the broker never saw.
        The 2026-09-08 book held 4 JPY-linked positions at once — one
        JPY headline would have hit all four.
        """
        exposure: Dict[str, float] = {}
        seen_syms: Set[str] = set()

        def _apply(sym: str, direction: str) -> None:
            s = self._ctrader_instrument_key(sym)
            if len(s) < 6:
                return
            sign = 1.0 if str(direction or "").upper() == "BUY" else -1.0
            exposure[s[:3]] = exposure.get(s[:3], 0.0) + sign
            exposure[s[3:6]] = exposure.get(s[3:6], 0.0) - sign

        try:
            for p in (ctrader_service.get_positions() or []):
                sym = self._ctrader_instrument_key(p.get("symbol"))
                if not sym:
                    continue
                seen_syms.add(sym)
                _apply(sym, p.get("direction") or p.get("side"))
        except Exception as err:
            logger.warning(f"Could not read broker positions for exposure: {err}")
        try:
            for row in open_ctrader_db_positions():
                sym = self._ctrader_instrument_key(row.get("symbol"))
                if sym and sym not in seen_syms:
                    seen_syms.add(sym)
                    _apply(sym, row.get("direction"))
        except Exception as err:
            logger.warning(f"Could not read DB positions for exposure: {err}")
        return exposure

    def _currency_exposure_slots_available(self, symbol: str, direction: str) -> bool:
        """True unless the candidate piles onto an at-cap currency cluster.

        Only blocks when the candidate INCREASES |net exposure| beyond the
        cap — trades that reduce or hedge an existing cluster stay allowed.
        """
        cap = float(self.execution_config.get("max_currency_exposure") or 0)
        if cap <= 0:
            return True
        sym = self._ctrader_instrument_key(symbol)
        if len(sym) < 6:
            return True
        exposure = self._open_ctrader_currency_exposure()
        sign = 1.0 if str(direction or "").upper() == "BUY" else -1.0
        for curr, delta in ((sym[:3], sign), (sym[3:6], -sign)):
            current = exposure.get(curr, 0.0)
            if abs(current) >= cap and abs(current + delta) > abs(current):
                return False
        return True

    def _same_base_slots_available(self, symbol: str) -> bool:
        cap = int(self.execution_config.get("max_same_base") or 0)
        if cap <= 0:
            return True
        base = self._symbol_base(symbol)
        return self._open_ctrader_base_counts().get(base, 0) < cap

    def _venue_closed_backoff_seconds(self) -> float:
        try:
            value = float(os.getenv("VENUE_CLOSED_BACKOFF_SECONDS", "900"))
        except (TypeError, ValueError):
            value = 900.0
        return value if value > 0 else 900.0

    def _note_venue_closed(self, venue: str, symbol: str) -> None:
        """Log once per backoff window so weekend polls do not spam MARKET_CLOSED."""
        now = time.time()
        until = float(self._venue_closed_until.get(venue) or 0.0)
        if now < until:
            return
        backoff = self._venue_closed_backoff_seconds()
        self._venue_closed_until[venue] = now + backoff
        logger.info(
            "[%s] %s venue closed — skipping IC orders/scans for %.0fs (weekend/session closed)",
            symbol,
            venue,
            backoff,
        )

    def _ctrader_venue_closed(self, symbol: str) -> bool:
        if is_venue_open(symbol):
            return False
        self._note_venue_closed("ctrader", symbol)
        return True

    def _ctrader_entry_cutoff(self, symbol: str) -> bool:
        """True only when CTRADER_ENTRY_CUTOFF_MODE=enforce and we are in the window.

        Default ``shadow`` logs and never skips, so merge does not change live
        Friday/daily-break entries.
        """
        decision = evaluate_entry_cutoff(symbol)
        if decision.get("would_block") and decision.get("mode") == "shadow":
            logger.info(
                "[%s] ENTRY CUTOFF shadow: %s (minutes_until_close=%s)",
                symbol, decision.get("reason"), decision.get("minutes_until_close"),
            )
        if decision.get("blocked"):
            logger.info("[%s] ENTRY CUTOFF enforce skip: %s", symbol, decision.get("reason"))
            return True
        return False

    def _ensure_fresh_ctrader_equity(self, max_age: float) -> Optional[float]:
        """Return the cTrader snapshot age after trying to refresh a stale one.

        When the snapshot is older than max_age, send one read-only
        ProtoOATraderReq and wait at most CTRADER_EQUITY_WAIT_SEC (default 3)
        for the answer. Returns the (possibly new) age, or None if unknown.
        """
        age_fn = getattr(ctrader_service, "balance_age_sec", None)
        if not callable(age_fn):
            return None
        age = age_fn()
        if age is None or age <= max_age:
            return age
        refresh = getattr(ctrader_service, "request_balance_refresh", None)
        if not callable(refresh):
            return age
        since = float(getattr(ctrader_service, "_balance_updated_at", 0.0) or 0.0)
        requested = refresh()
        try:
            wait = float(os.getenv("CTRADER_EQUITY_WAIT_SEC", "3") or 3)
        except ValueError:
            wait = 3.0
        wait = max(0.0, min(wait, 10.0))
        waiter = getattr(ctrader_service, "wait_for_balance_update", None)
        if requested and wait > 0 and callable(waiter):
            try:
                if waiter(since if isinstance(since, (int, float)) else 0.0, wait) is True:
                    new_age = age_fn()
                    logger.info("cTrader equity refreshed before sizing (age %.0fs -> %s)",
                                age, "n/a" if new_age is None else f"{new_age:.0f}s")
                    return new_age
            except Exception as e:
                logger.debug("cTrader equity wait failed: %s", e)
        return age_fn()

    def _account_equity(self) -> float:
        """Live cTrader equity when connected; otherwise a conservative fallback.

        A live account with no snapshot must not inherit the $10k paper override —
        that sized 0.10 lots on a ~$159 IC Markets book.
        """
        try:
            max_age = float(os.getenv("CTRADER_EQUITY_MAX_AGE_SEC", "900") or 900)
            # Refresh a stale snapshot (read-only) and wait briefly for it.
            age = self._ensure_fresh_ctrader_equity(max_age)
            equity = float(getattr(ctrader_service, "equity", 0) or 0)
            if equity > 0 and age is not None and age > max_age:
                # Still stale after the bounded wait: never size a new trade
                # off an old snapshot; use the conservative fallback.
                fallback = float(os.getenv("CTRADER_FALLBACK_EQUITY", "150"))
                logger.warning(
                    "cTrader equity snapshot is %.0fs old (> %.0fs); sizing on min(snapshot, "
                    "fallback $%.0f) until refreshed",
                    age, max_age, fallback,
                )
                return min(equity, fallback)
            if equity > 0:
                return equity
        except Exception:
            pass
        if ctrader_service.has_credentials():
            return float(os.getenv("CTRADER_FALLBACK_EQUITY", "150"))
        return float(self.timing_config.get("account_equity_override") or 10_000.0)

    def prune_candidates(self, now_ts: Optional[int] = None) -> int:
        """Drop expired/cancelled rows so the in-memory queue cannot grow without bound."""
        now_ts = now_ts or int(time.time())
        kept: Dict[str, Dict[str, Any]] = {}
        removed = 0
        for cid, cand in self.candidates.items():
            status = cand.get("status")
            latest = int(cand.get("latest_exec_at") or 0)
            if status in (CandidateStatus.EXPIRED, CandidateStatus.CANCELLED):
                removed += 1
                continue
            if latest and now_ts > latest and status != CandidateStatus.EXECUTED:
                removed += 1
                continue
            kept[cid] = cand
        max_keep = int(self.execution_config.get("max_candidates") or 200)
        if len(kept) > max_keep:
            executed = [
                c for c in kept.values()
                if c.get("status") == CandidateStatus.EXECUTED
            ]
            others = [
                c for c in kept.values()
                if c.get("status") != CandidateStatus.EXECUTED
            ]
            others.sort(key=lambda c: str(c.get("created_at") or ""), reverse=True)
            # Never evict in-TTL EXECUTED rows — they are the re-arm brake.
            room = max(0, max_keep - len(executed))
            kept_rows = list(executed) + others[:room]
            kept = {c["id"]: c for c in kept_rows if c.get("id")}
            removed += len(self.candidates) - len(kept)
        self.candidates = kept
        return removed
    def _ctrader_execution_slots_remaining(self) -> int:
        cap = int(self.execution_config.get("max_open_ctrader_positions", 10))
        return max(0, cap - self._open_ctrader_position_count())

    def _ctrader_execution_slot_available(self) -> bool:
        return self._ctrader_execution_slots_remaining() > 0

    def clear_candidates(self, statuses: Optional[List[str]] = None) -> int:
        """Drop in-memory candidates (default: everything except EXECUTED)."""
        if statuses is None:
            statuses = [
                CandidateStatus.PENDING,
                CandidateStatus.READY,
                CandidateStatus.EXPIRED,
                CandidateStatus.CANCELLED,
            ]
        removed = 0
        for cid, cand in list(self.candidates.items()):
            if cand.get("status") in statuses:
                del self.candidates[cid]
                removed += 1
        return removed
    def _candidate_epoch(self, cand: Dict[str, Any]) -> Optional[float]:
        """Unix timestamp for TTL age. Prefer executed/created ISO, else latest_exec_at."""
        for key in ("executed_at", "created_at"):
            raw = cand.get(key)
            if not raw:
                continue
            try:
                if isinstance(raw, datetime):
                    dt = raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
                else:
                    dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp()
            except Exception:
                continue
        latest = cand.get("latest_exec_at")
        if isinstance(latest, (int, float)):
            return float(latest)
        return None

    def _prune_terminal_candidates(self, now_ts: Optional[int] = None) -> int:
        """Drop EXECUTED/EXPIRED/CANCELLED candidates older than 24h.

        Called on every scan/queue so the in-memory store cannot grow without bound.
        Live PENDING/READY candidates are never pruned here.
        """
        now = int(now_ts if now_ts is not None else time.time())
        removed = 0
        for cid, cand in list(self.candidates.items()):
            if cand.get("status") not in TERMINAL_CANDIDATE_STATUSES:
                continue
            epoch = self._candidate_epoch(cand)
            if epoch is None:
                continue
            if now - epoch >= CANDIDATE_TTL_SECONDS:
                del self.candidates[cid]
                removed += 1
        if removed:
            logger.info("Pruned %s terminal signal candidates older than 24h", removed)
        return removed
    MIN_FEATURE_BARS = 20
    # Entries trigger on the signal timeframe, but stops are sized from a
    # slower one. M5 ATR on a quiet pair produced 2 pip stops that the broker
    # discarded outright, leaving positions with no protection at all.
    STOP_TIMEFRAME = os.getenv("SIGNAL_STOP_TIMEFRAME", "H1")

    @staticmethod
    def stop_atr(features: Dict[str, Any]) -> float:
        """ATR to size protective levels from, falling back to the signal ATR."""
        return float(features.get("stop_atr") or features.get("atr") or 0.0)

    async def _attach_stop_atr(self, symbol: str, broker: str, features: Dict[str, Any]) -> None:
        """Add a slower-timeframe ATR for stop sizing.

        Leaves `atr` untouched so entry triggers keep their signal-timeframe
        sensitivity. On any failure the signal ATR is used and the broker
        minimum-distance clamp remains the backstop.
        """
        tf = self.STOP_TIMEFRAME
        if not tf or tf == "":
            return
        try:
            if broker == "ctrader":
                bars = await asyncio.to_thread(
                    ctrader_service.get_trendbars, symbol, tf, count=60
                )
            else:
                bars = await binance_market_data.get_klines(
                    symbol, interval=tf_to_binance_interval(tf), limit=60
                )
            slow = self._compute_features(bars)
            if slow and slow.get("atr"):
                features["stop_atr"] = slow["atr"]
                features["stop_timeframe"] = tf
            if slow and slow.get("trend"):
                # Higher-timeframe trend context for counter-trend gating
                # (FADE shorts into H1 rallies were the biggest losing cohort).
                features["h1_trend"] = slow["trend"]
            if bars and len(bars) >= (21 if broker == "ctrader" else 25):
                # cTrader get_trendbars() already returns only closed candles;
                # Binance klines include the currently forming candle as bars[-1].
                closed_h1 = bars if broker == "ctrader" else bars[:-1]
                h1_closes = [float(b["close"]) for b in closed_h1]
                prev20 = closed_h1[-21:-1]
                if len(prev20) >= 20:
                    k50 = 2.0 / (min(50, len(h1_closes)) + 1.0)
                    ema50 = h1_closes[0]
                    for px in h1_closes[1:]:
                        ema50 = (px * k50) + (ema50 * (1.0 - k50))
                    features["h1_close"] = h1_closes[-1]
                    features["h1_prev20_high"] = max(float(b["high"]) for b in prev20)
                    features["h1_prev20_low"] = min(float(b["low"]) for b in prev20)
                    features["h1_ema50"] = round(ema50, 5)
                    features["h1_bar_ts"] = (
                        closed_h1[-1].get("time")
                        or closed_h1[-1].get("date")
                        or closed_h1[-1].get("open_time")
                    )
            if self._htf_filter_enabled() and tf == "H1":
                htf_bars = await self._fetch_htf_h1_bars(symbol, broker, bars or [])
                htf_ind = self._compute_htf_indicators(htf_bars)
                if htf_ind:
                    features.update(htf_ind)
        except Exception as err:
            logger.warning(f"{symbol}: {tf} stop ATR unavailable ({err}); using signal ATR")

    @staticmethod
    def _htf_filter_enabled() -> bool:
        return (os.getenv("HTF_FILTER_ENABLED", "false") or "false").strip().lower() in {
            "1", "true", "yes", "on",
        }

    @staticmethod
    def _htf_filter_strategies() -> set:
        raw = os.getenv(
            "HTF_FILTER_STRATEGIES",
            "DONCHIAN_H1_BREAKOUT,SLINGSHOT_PULLBACK_REENTRY",
        ) or ""
        return {s.strip().upper() for s in raw.split(",") if s.strip()}

    @staticmethod
    def _htf_max_atr_pct() -> float:
        try:
            return float(os.getenv("HTF_FILTER_MAX_ATR_PCT", "0.022") or 0.022)
        except (TypeError, ValueError):
            return 0.022

    @staticmethod
    def _compute_htf_indicators(bars: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Compute H1 EMA200, EMA480 (adjust=False) and ATR(14)/price on closed H1 bars."""
        if not bars or len(bars) < 481:
            return None
        closed = bars[:-1] if len(bars) > 480 else bars
        if len(closed) < 480:
            return None
        closes = [float(b["close"]) for b in closed]
        highs = [float(b["high"]) for b in closed]
        lows = [float(b["low"]) for b in closed]
        k200 = 2.0 / 201.0
        k480 = 2.0 / 481.0
        ema200 = closes[0]
        ema480 = closes[0]
        for px in closes[1:]:
            ema200 = (px * k200) + (ema200 * (1.0 - k200))
            ema480 = (px * k480) + (ema480 * (1.0 - k480))
        trs = []
        for i in range(len(closed) - 14, len(closed)):
            tr = max(
                highs[i] - lows[i],
                abs(highs[i] - closes[i - 1]),
                abs(lows[i] - closes[i - 1]),
            )
            trs.append(tr)
        atr14 = sum(trs) / len(trs) if trs else 0.0
        price = closes[-1]
        if price <= 0 or atr14 <= 0:
            return None
        bar_ts = (
            closed[-1].get("time")
            or closed[-1].get("date")
            or closed[-1].get("open_time")
        )
        return {
            "h1_ema200": round(ema200, 5),
            "h1_ema480": round(ema480, 5),
            "h1_atr14": round(atr14, 5),
            "h1_atr_pct": round(atr14 / price, 6),
            "h1_htf_bar_ts": str(bar_ts) if bar_ts is not None else "",
        }

    async def _fetch_htf_h1_bars(
        self, symbol: str, broker: str, existing_bars: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Ensure >=485 H1 bars for EMA480; caches 5 min per symbol."""
        if existing_bars and len(existing_bars) >= 485:
            return existing_bars
        cache = getattr(self, "_htf_bar_cache", None)
        if cache is None:
            cache = {}
            self._htf_bar_cache = cache
        canon = self._ctrader_instrument_key(symbol)
        now_m = time.monotonic()
        hit = cache.get(canon)
        if hit and (now_m - hit[0]) < 300.0 and len(hit[1]) >= 485:
            return hit[1]
        fetched: List[Dict[str, Any]] = []
        asset = classify_symbol(symbol)
        if asset == "crypto":
            try:
                bsym = canon if canon.endswith("USDT") else (canon + "T" if canon.endswith("USD") else canon)
                fetched = await binance_market_data.get_klines(bsym, interval="1h", limit=600)
            except Exception as err:
                logger.debug(f"[{symbol}] HTF Binance H1 fetch failed: {err}")
        else:
            try:
                from backend.services.market_data_fallback import history_with_source
                df, _src = await asyncio.to_thread(history_with_source, symbol, "6mo", "1h")
                if df is not None and len(df) >= 485:
                    for idx, row in df.iterrows():
                        fetched.append({
                            "date": str(idx),
                            "open": float(row["Open"]),
                            "high": float(row["High"]),
                            "low": float(row["Low"]),
                            "close": float(row["Close"]),
                            "volume": float(row.get("Volume", 0.0) or 0.0),
                        })
            except Exception as err:
                logger.debug(f"[{symbol}] HTF fallback H1 fetch failed: {err}")
            if len(fetched) < 485:
                try:
                    ct_bars = await asyncio.to_thread(
                        ctrader_service.get_trendbars, symbol, "H1", None, None, 600
                    )
                    if ct_bars and len(ct_bars) >= 485:
                        fetched = list(ct_bars)
                except Exception as err:
                    logger.debug(f"[{symbol}] HTF cTrader H1 fallback failed: {err}")
        if len(fetched) >= 485:
            cache[canon] = (now_m, fetched)
            return fetched
        return existing_bars

    def _evaluate_htf_filter(
        self, symbol: str, strategy: str, direction: str, features: Dict[str, Any]
    ) -> Optional[str]:
        """HTF EMA200 vs EMA480 + ATR(14)/price < 2.2% filter. Returns veto reason or None."""
        if not self._htf_filter_enabled():
            return None
        strat_key = (strategy or "").strip().upper()
        if strat_key not in self._htf_filter_strategies():
            return None
        side = (direction or "").strip().upper()
        ema200 = features.get("h1_ema200")
        ema480 = features.get("h1_ema480")
        atr_pct = features.get("h1_atr_pct")
        bar_ts = str(features.get("h1_htf_bar_ts") or features.get("h1_bar_ts") or "")
        max_atr = self._htf_max_atr_pct()
        reason = None
        if ema200 is None or ema480 is None or atr_pct is None:
            reason = "HTF filter veto: insufficient H1 history for EMA480/ATR14"
        elif float(atr_pct) >= max_atr:
            reason = f"HTF filter veto: H1 ATR14/price {float(atr_pct)*100:.2f}% >= {max_atr*100:.2f}%"
        elif side == "BUY" and not (float(ema200) > float(ema480)):
            reason = f"HTF filter veto: BUY blocked (H1 EMA200={float(ema200):.2f} <= EMA480={float(ema480):.2f})"
        elif side == "SELL" and not (float(ema200) < float(ema480)):
            reason = f"HTF filter veto: SELL blocked (H1 EMA200={float(ema200):.2f} >= EMA480={float(ema480):.2f})"
        if reason:
            logged = getattr(self, "_htf_veto_logged", None)
            if logged is None:
                logged = {}
                self._htf_veto_logged = logged
            log_key = (strat_key, self._ctrader_instrument_key(symbol), side)
            if logged.get(log_key) != bar_ts or not bar_ts:
                logged[log_key] = bar_ts
                logger.info(f"[{symbol}] {strat_key} {reason} (bar={bar_ts or 'n/a'})")
        return reason

    @staticmethod
    def _strategy_risk_pct_override(strategy: Optional[str]) -> Optional[float]:
        if not strategy:
            return None
        raw = (os.getenv("STRATEGY_RISK_PCT_OVERRIDES") or "").strip()
        if not raw:
            return None
        target = strategy.strip().upper()
        for part in raw.split(","):
            if ":" not in part:
                continue
            k, v = part.split(":", 1)
            if k.strip().upper() == target:
                try:
                    val = float(v.strip())
                    if val > 0:
                        return val
                except ValueError:
                    return None
        return None

    @staticmethod
    def _compute_features(bars: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Compute standard technical indicators from candlestick bars.

        Returns None when there is not enough history. The previous placeholder
        (price 1.0, RSI 50, volatility 0.1%) looked exactly like a compressed
        range, so an empty API response would fire a straddle candidate on
        fabricated data. Callers must skip the symbol instead.
        """
        if not bars or len(bars) < SignalCandidateEngine.MIN_FEATURE_BARS:
            return None

        closes = [b["close"] for b in bars]
        highs = [b["high"] for b in bars]
        lows = [b["low"] for b in bars]

        last_close = closes[-1]

        # ATR calculation (simple true range over last min(14, len))
        n = min(14, len(bars) - 1)
        trs = []
        for i in range(len(bars) - n, len(bars)):
            h_l = highs[i] - lows[i]
            h_cp = abs(highs[i] - closes[i - 1])
            l_cp = abs(lows[i] - closes[i - 1])
            trs.append(max(h_l, h_cp, l_cp))
        atr = sum(trs) / len(trs) if trs else (highs[-1] - lows[-1])
        if last_close > 0 and atr > last_close * 0.05:
            logger.warning(
                "ATR %s exceeds 5%% of price %s — clamping (possible JPY scale mismatch)",
                atr,
                last_close,
            )
            atr = last_close * 0.012

        # Simple RSI (14 period)
        gains, losses = [], []
        for i in range(1, len(closes)):
            diff = closes[i] - closes[i - 1]
            if diff >= 0:
                gains.append(diff)
                losses.append(0.0)
            else:
                gains.append(0.0)
                losses.append(abs(diff))

        avg_gain = sum(gains[-14:]) / 14 if len(gains) >= 14 else 0.0001
        avg_loss = sum(losses[-14:]) / 14 if len(losses) >= 14 else 0.0001
        rs = avg_gain / (avg_loss if avg_loss != 0 else 0.00001)
        rsi = 100 - (100 / (1 + rs))

        # EMAs
        def _ema(series, period):
            k = 2 / (period + 1)
            ema = series[0]
            for price in series[1:]:
                ema = (price * k) + (ema * (1 - k))
            return ema

        ema_fast = _ema(closes, min(9, len(closes)))
        ema_slow = _ema(closes, min(21, len(closes)))

        trend = "BULLISH" if ema_fast > ema_slow else "BEARISH" if ema_fast < ema_slow else "NEUTRAL"
        volatility_pct = (atr / last_close) * 100 if last_close > 0 else 0.1

        # ADX calculation (14 period)
        adx = 0.0
        if len(bars) >= 15:
            try:
                import pandas as pd
                s_high = pd.Series(highs, dtype=float)
                s_low = pd.Series(lows, dtype=float)
                s_close = pd.Series(closes, dtype=float)
                up_move = s_high.diff()
                down_move = -s_low.diff()
                plus_dm = up_move.where((up_move > down_move) & (up_move > 0), 0.0)
                minus_dm = down_move.where((down_move > up_move) & (down_move > 0), 0.0)
                tr = pd.concat([
                    s_high - s_low,
                    (s_high - s_close.shift()).abs(),
                    (s_low - s_close.shift()).abs(),
                ], axis=1).max(axis=1)
                period = min(14, len(bars) - 1)
                atr_s = tr.ewm(span=period, adjust=False).mean()
                plus_di = 100 * plus_dm.ewm(span=period, adjust=False).mean() / (atr_s + 1e-9)
                minus_di = 100 * minus_dm.ewm(span=period, adjust=False).mean() / (atr_s + 1e-9)
                dx = (100 * (plus_di - minus_di).abs() / (plus_di + minus_di + 1e-9))
                adx_val = dx.ewm(span=period, adjust=False).mean()
                adx = float(adx_val.iloc[-1])
            except Exception as err:
                logger.debug(f"ADX computation fallback: {err}")
                adx = 25.0

        last_bar = bars[-1] if isinstance(bars[-1], dict) else {}
        if "open" in last_bar and last_bar.get("open") is not None:
            bar_open = float(last_bar["open"])
            bar_range = max(highs[-1] - lows[-1], 1e-9)
            lower_wick = min(last_close, bar_open) - lows[-1]
            upper_wick = highs[-1] - max(last_close, bar_open)
            bullish_rejection = bool(
                last_close > bar_open or lower_wick >= 0.40 * bar_range
            )
            bearish_rejection = bool(
                last_close < bar_open or upper_wick >= 0.40 * bar_range
            )
        else:
            bullish_rejection = True
            bearish_rejection = True

        return {
            "last_close": last_close,
            "atr": round(atr, 5),
            "rsi": round(rsi, 2),
            "adx": round(adx, 2),
            "ema_fast": round(ema_fast, 5),
            "ema_slow": round(ema_slow, 5),
            "trend": trend,
            "volatility_pct": round(volatility_pct, 3),
            "recent_high": max(highs[-10:]),
            "recent_low": min(lows[-10:]),
            "bullish_rejection": bullish_rejection,
            "bearish_rejection": bearish_rejection,
        }

    # ── Strategy 1: Momentum (Trend + Breakout Confirmation) ─────────────────
    def _evaluate_momentum(self, symbol: str, features: Dict[str, Any], broker: str) -> Optional[Dict[str, Any]]:
        if not self.timing_config["strategies_enabled"].get("momentum", True):
            return None

        # Check ADX / Chop filter: do not trade momentum breakouts during low-ADX range/consolidation
        adx_val = float(features.get("adx", 0.0))
        if adx_val < self.momentum_min_adx:
            logger.info(
                f"[{symbol}] MOMENTUM veto: ADX {adx_val:.1f} < {self.momentum_min_adx} indicates choppy/ranging market"
            )
            return None

        # Bullish momentum: EMA trend is BULLISH + RSI between 52 and 72 (healthy impulse)
        # Bearish momentum: EMA trend is BEARISH + RSI between 28 and 48
        direction = None
        if features["trend"] == "BULLISH" and 52 <= features["rsi"] <= 72:
            direction = "BUY"
        elif features["trend"] == "BEARISH" and 28 <= features["rsi"] <= 48:
            direction = "SELL"

        if not direction:
            return None

        # Higher-timeframe trend alignment: never trade M5 momentum against H1 trend
        h1_trend = features.get("h1_trend")
        if h1_trend == "BEARISH" and direction == "BUY":
            logger.info(
                f"[{symbol}] MOMENTUM veto: BUY impulse against H1 BEARISH trend"
            )
            return None
        if h1_trend == "BULLISH" and direction == "SELL":
            logger.info(
                f"[{symbol}] MOMENTUM veto: SELL impulse against H1 BULLISH trend"
            )
            return None

        price = features["last_close"]
        atr = self.stop_atr(features)

        if direction == "BUY":
            sl = round(price - (1.2 * atr), 5)
            tp = round(price + (3.0 * atr), 5)
        else:
            sl = round(price + (1.2 * atr), 5)
            tp = round(price - (3.0 * atr), 5)

        return {
            "strategy": "MOMENTUM_TREND_PULSE",
            "direction": direction,
            "entry_price": price,
            "stop_loss": sl,
            "take_profit": tp,
            "timing_mode": TimingMode.POST_REACTION,
            "confidence": 0.82,
            "reason": f"M5 {direction} momentum confirmed. RSI {features['rsi']} aligned with {features['trend']} trend (ADX {adx_val:.1f}).",
        }

    # ── Strategy 2: Fade (Contrarian Mean-Reversion) ─────────────────────────
    def _evaluate_fade(self, symbol: str, features: Dict[str, Any], broker: str) -> Optional[Dict[str, Any]]:
        if not self.timing_config["strategies_enabled"].get("fade", True):
            return None

        # Overextended spike: RSI > 75 (overbought -> Fade Short) or RSI < 25 (oversold -> Fade Long)
        direction = None
        if features["rsi"] >= 75:
            direction = "SELL"
        elif features["rsi"] <= 25:
            direction = "BUY"

        if not direction:
            return None

        # H1 trend alignment: fading an H1 rally/selloff is shorting strength.
        # 2026-09-08 live: 15 FADE trades, 19/21 SELLs, net negative — the
        # strategy was systematically counter-trend. Block fades that fight
        # the H1 EMA cross; allow when H1 is unavailable or NEUTRAL.
        if self._fade_h1_filter_enabled():
            h1_trend = features.get("h1_trend")
            if h1_trend == "BULLISH" and direction == "SELL":
                logger.info(
                    f"[{symbol}] FADE veto: SELL overbought spike against H1 BULLISH trend"
                )
                return None
            if h1_trend == "BEARISH" and direction == "BUY":
                logger.info(
                    f"[{symbol}] FADE veto: BUY oversold dip against H1 BEARISH trend"
                )
                return None

        price = features["last_close"]
        atr = self.stop_atr(features)

        if direction == "BUY":
            sl = round(max(features["recent_low"] - (0.5 * atr), price - (2.0 * atr)), 5)
            tp = round(features["ema_slow"], 5)
            sl_dist = price - sl
            tp_dist = tp - price
        else:
            sl = round(min(features["recent_high"] + (0.5 * atr), price + (2.0 * atr)), 5)
            tp = round(features["ema_slow"], 5)
            sl_dist = sl - price
            tp_dist = price - tp

        if sl_dist <= 0 or tp_dist <= 0 or (tp_dist / sl_dist) < 1.5:
            logger.info(
                f"[{symbol}] FADE veto: poor reward/risk geometry "
                f"(tp_dist={tp_dist:.5f}, sl_dist={sl_dist:.5f})"
            )
            return None

        return {
            "strategy": "FADE_OVEREXTENSION",
            "direction": direction,
            "entry_price": price,
            "stop_loss": sl,
            "take_profit": tp,
            "timing_mode": TimingMode.POST_REACTION,
            "confidence": 0.78,
            "reason": f"Extreme RSI {features['rsi']} reached. Fading overbought/oversold surge back to mean {features['ema_slow']}.",
        }

    # ── Strategy 3: Straddle (Pre-Event Compression Bracket) ─────────────────
    def _evaluate_straddle(self, symbol: str, features: Dict[str, Any], broker: str) -> Optional[Dict[str, Any]]:
        if not self.timing_config["strategies_enabled"].get("straddle", True):
            return None

        # Low volatility compression before catalyst (volatility_pct < 0.15% or RSI near 50)
        if 46 <= features["rsi"] <= 54 and features["volatility_pct"] < 0.25:
            price = features["last_close"]
            atr = self.stop_atr(features)
            upper_bracket = round(features["recent_high"] + (0.4 * atr), 5)
            lower_bracket = round(features["recent_low"] - (0.4 * atr), 5)
            h1_trend = features.get("h1_trend")
            m5_trend = features.get("trend")
            direction = (
                "SELL"
                if h1_trend == "BEARISH" or (m5_trend == "BEARISH" and h1_trend != "BULLISH")
                else "BUY"
            )
            if direction == "BUY":
                sl = round(price - (1.0 * atr), 5)
                tp = round(price + (2.0 * atr), 5)
            else:
                sl = round(price + (1.0 * atr), 5)
                tp = round(price - (2.0 * atr), 5)

            return {
                "strategy": "STRADDLE_VOLATILITY_BRACKET",
                "direction": direction,
                "entry_price": price,
                "stop_loss": sl,
                "take_profit": tp,
                "timing_mode": TimingMode.PRE_EVENT,
                "confidence": 0.75,
                "reason": f"Tight range compression. Volatility {features['volatility_pct']}%. Pre-event bracket around {lower_bracket} - {upper_bracket}.",
            }
        return None

    @classmethod
    def _is_shadow_candidate(
        cls,
        strategy: str,
        direction: Optional[str] = None,
        symbol: Optional[str] = None,
    ) -> bool:
        return is_shadow_strategy(
            str(strategy or ""), direction=direction, symbol=symbol
        )

    @staticmethod
    def _is_fx_session_blocked(
        symbol: str, broker: str, now_dt: Optional[datetime] = None
    ) -> bool:
        """Block FX/metal M5 scans during dead Asian wide-spread hours (e.g. 0-6 UTC)."""
        if broker != "ctrader":
            return False
        raw = (os.getenv("CTRADER_FX_BLOCK_HOURS_UTC") or "").strip()
        if not raw:
            return False
        asset = classify_symbol(symbol)
        if asset not in ("forex", "metal"):
            return False
        dt = now_dt or datetime.now(timezone.utc)
        hr = dt.astimezone(timezone.utc).hour if dt.tzinfo else dt.hour
        for part in raw.split(","):
            token = part.strip()
            if not token:
                continue
            if "-" in token:
                try:
                    start_s, end_s = token.split("-", 1)
                    start_h, end_h = int(start_s), int(end_s)
                    if start_h <= end_h and start_h <= hr < end_h:
                        return True
                    if start_h > end_h and (hr >= start_h or hr < end_h):
                        return True
                except ValueError:
                    continue
            else:
                try:
                    if hr == int(token):
                        return True
                except ValueError:
                    continue
        return False

    @classmethod
    def _devils_advocate_size_mult(cls, symbol: str, direction: str) -> float:
        """Smooth 0.5x size dampener when recent Devil's Advocate risk_score >= 75."""
        if (os.getenv("DEVILS_ADVOCATE_HIGH_RISK_DAMPEN", "false") or "false").strip().lower() not in {
            "1", "true", "yes", "on",
        }:
            return 1.0
        try:
            from datetime import timedelta
            from backend.database.connection import SessionLocal
            from backend.database.models import DevilsAdvocateEvent

            canon = cls._ctrader_instrument_key(symbol)
            cutoff = datetime.now(timezone.utc) - timedelta(hours=2)
            db = SessionLocal()
            try:
                rows = (
                    db.query(DevilsAdvocateEvent)
                    .filter(
                        DevilsAdvocateEvent.created_at >= cutoff,
                        DevilsAdvocateEvent.direction == str(direction or "").upper(),
                        DevilsAdvocateEvent.risk_score >= 75,
                    )
                    .order_by(DevilsAdvocateEvent.id.desc())
                    .limit(10)
                    .all()
                )
                for r in rows:
                    if cls._ctrader_instrument_key(r.symbol) == canon:
                        return 0.5
            finally:
                db.close()
        except Exception:
            pass
        return 1.0

    def _record_shadow_signal(
        self,
        symbol: str,
        raw_signal: Dict[str, Any],
        now_ts: int,
        *,
        broker: Optional[str] = None,
        size_data: Optional[Dict[str, Any]] = None,
        source: str = "live_scan",
    ) -> None:
        """Persist a shadow-only candidate to shadow_strategy_trades and TradingSignal."""
        strat = str(raw_signal.get("strategy") or "")
        direction = str(raw_signal.get("direction") or "").upper()
        try:
            from backend.services.shadow_strategy_tracker import record_shadow_strategy_candidate
            sd = size_data or {}
            _size = sd.get("lots") if sd.get("lots") is not None else sd.get("quantity")
            _risk = sd.get("actual_stop_usd") if sd.get("actual_stop_usd") is not None else sd.get("risk_usd")
            record_shadow_strategy_candidate(
                symbol=symbol,
                strategy=strat,
                direction=direction,
                entry_price=raw_signal.get("entry_price"),
                stop_loss=raw_signal.get("stop_loss"),
                take_profit=raw_signal.get("take_profit"),
                broker=broker,
                signal_time=datetime.fromtimestamp(int(now_ts), tz=timezone.utc),
                bar_ts=raw_signal.get("h1_bar_ts") or raw_signal.get("bar_ts"),
                size=float(_size) if _size is not None else None,
                risk_usd=float(_risk) if _risk is not None else None,
                confidence=float(raw_signal.get("confidence") or 0.0),
                reason=str(raw_signal.get("reason") or ""),
                source=source,
            )
        except Exception as _sst_err:
            logger.debug(f"[{symbol}] shadow_strategy_trades persist skipped: {_sst_err}")
        try:
            # SHADOW_LIMIT_PULLBACK (phase a, shadow only): log a pending limit order
            # for shadow-recorded Donchian/Slingshot signals. Never affects trading.
            from backend.services.shadow_limit_pullback import schedule_record as _slp_record
            _slp_record(
                symbol=symbol,
                strategy=strat,
                direction=direction,
                signal_price=raw_signal.get("entry_price"),
                stop_loss=raw_signal.get("stop_loss"),
                take_profit=raw_signal.get("take_profit"),
                broker=broker,
                signal_time=datetime.fromtimestamp(int(now_ts), tz=timezone.utc),
                bar_ts=raw_signal.get("h1_bar_ts") or raw_signal.get("bar_ts"),
                approval="shadow_candidate",
            )
        except Exception as _slp_err:
            logger.debug(f"[{symbol}] shadow limit pullback skipped: {_slp_err}")
        canon_sym = self._ctrader_instrument_key(symbol)
        key = (canon_sym, strat.upper(), direction)
        cache = getattr(self, "_shadow_logged_until", None)
        if cache is None:
            cache = {}
            self._shadow_logged_until = cache
        if cache.get(key, 0) > now_ts:
            return
        dedup_sec = max(60, int(os.getenv("SHADOW_SIGNAL_DEDUP_SEC", "3600")))
        cache[key] = now_ts + dedup_sec
        try:
            from backend.database.connection import SessionLocal
            from backend.database.models import TradingSignal

            db = SessionLocal()
            try:
                db.add(
                    TradingSignal(
                        symbol=symbol.upper(),
                        strategy=strat,
                        direction=direction,
                        confidence=float(raw_signal.get("confidence") or 0.0),
                        entry_price=raw_signal.get("entry_price"),
                        stop_loss=raw_signal.get("stop_loss"),
                        take_profit=raw_signal.get("take_profit"),
                        status="rejected",
                        reasoning=f"shadow_strategy ({strat}) | {raw_signal.get('reason') or ''}",
                    )
                )
                db.commit()
            finally:
                db.close()
        except Exception as err:
            logger.debug(f"[{symbol}] shadow signal persist skipped: {err}")

    # ── Strategy 5: Donchian H1 Breakout (Crypto-Only Trend Continuation) ────
    def _evaluate_donchian_h1(self, symbol: str, features: Dict[str, Any], broker: str) -> Optional[Dict[str, Any]]:
        """20-bar H1 Donchian breakout aligned with H1 EMA50 (crypto-only).

        62-day walk-forward net of $7/lot + spread: BTCUSD +13.30R (PF 1.44, n=64),
        ETHUSD +2.30R (PF 1.07, n=58), both BUY and SELL positive. FX/gold failed
        breakout tests and are excluded by DONCHIAN_H1_SYMBOLS.
        """
        enabled = (os.getenv("DONCHIAN_H1_LIVE_ENABLED", "false") or "false").strip().lower() in {
            "1", "true", "yes", "on",
        }
        if not enabled or broker != "ctrader":
            return None
        if not self.timing_config["strategies_enabled"].get("donchian_h1", True):
            return None

        canon = self._ctrader_instrument_key(symbol)
        allowed = {
            self._ctrader_instrument_key(s)
            for s in (os.getenv("DONCHIAN_H1_SYMBOLS", "BTCUSD,ETHUSD") or "").split(",")
            if s.strip()
        }
        if canon not in allowed:
            return None

        h1_close = features.get("h1_close")
        hh = features.get("h1_prev20_high")
        ll = features.get("h1_prev20_low")
        ema50 = features.get("h1_ema50")
        if h1_close is None or hh is None or ll is None or ema50 is None:
            return None

        direction = None
        if float(h1_close) > float(hh) and float(h1_close) > float(ema50):
            direction = "BUY"
        elif float(h1_close) < float(ll) and float(h1_close) < float(ema50):
            direction = "SELL"
        if not direction:
            return None

        h1_bar_ts = features.get("h1_bar_ts")
        if h1_bar_ts is not None:
            seen = getattr(self, "_donchian_h1_fired", None)
            if seen is not None and seen.get(canon) == h1_bar_ts:
                return None

        price = float(features["last_close"])
        atr = self.stop_atr(features)
        if atr <= 0:
            return None

        max_drift_atr = self._donchian_h1_max_drift_atr()
        drift = (price - float(hh)) if direction == "BUY" else (float(ll) - price)
        if max_drift_atr > 0 and drift > (max_drift_atr * atr):
            logger.info(
                f"[{symbol}] DONCHIAN_H1 veto: {direction} drift {drift:.5f} > "
                f"{max_drift_atr:.2f}xATR ({max_drift_atr * atr:.5f})"
            )
            return None

        if direction == "BUY":
            sl = round(price - (1.5 * atr), 5)
            tp = round(price + (3.5 * atr), 5)
        else:
            sl = round(price + (1.5 * atr), 5)
            tp = round(price - (3.5 * atr), 5)

        return {
            "strategy": "DONCHIAN_H1_BREAKOUT",
            "direction": direction,
            "entry_price": price,
            "stop_loss": sl,
            "take_profit": tp,
            "timing_mode": TimingMode.BAR_CLOSE,
            "confidence": 0.82,
            "h1_bar_ts": h1_bar_ts,
            "reason": (
                f"H1 20-bar Donchian {direction} breakout (close={h1_close:.2f}, "
                f"channel={ll:.2f}-{hh:.2f}, EMA50={ema50:.2f})."
            ),
        }

    DONCHIAN_H1_DEFAULT_MAX_DRIFT_ATR = 0.6

    @classmethod
    def _donchian_h1_max_drift_atr(cls) -> float:
        raw = os.getenv("DONCHIAN_H1_MAX_DRIFT_ATR")
        if raw is None or not str(raw).strip():
            return cls.DONCHIAN_H1_DEFAULT_MAX_DRIFT_ATR
        try:
            return float(raw)
        except (TypeError, ValueError):
            return cls.DONCHIAN_H1_DEFAULT_MAX_DRIFT_ATR

    def _mark_donchian_h1_fired(self, symbol: str, h1_bar_ts: Any) -> None:
        if h1_bar_ts is None:
            return
        canon = self._ctrader_instrument_key(symbol)
        seen = getattr(self, "_donchian_h1_fired", None)
        if seen is None:
            seen = {}
            self._donchian_h1_fired = seen
        seen[canon] = h1_bar_ts

    # ── Strategy 4: Slingshot (Rejection Reversal) ───────────────────────────
    def _evaluate_slingshot(self, symbol: str, features: Dict[str, Any], broker: str) -> Optional[Dict[str, Any]]:
        if not self.timing_config["strategies_enabled"].get("slingshot", True):
            return None

        # Rejection of extreme wick aligned with prevailing higher-timeframe trend.
        price = features["last_close"]
        atr = self.stop_atr(features)
        h1_trend = features.get("h1_trend")
        if features["trend"] == "BULLISH" and features["rsi"] < 42:
            if h1_trend == "BEARISH":
                logger.info(f"[{symbol}] SLINGSHOT veto: BUY pullback against H1 BEARISH trend")
                return None
            if not features.get("bullish_rejection", True):
                logger.info(f"[{symbol}] SLINGSHOT veto: BUY pullback lacks closed bullish rejection candle")
                return None
            # Bullish trend pulling back deeply, potential spring / slingshot long
            sl = round(features["recent_low"] - (0.3 * atr), 5)
            risk = max(price - sl, 0.5 * atr)
            tp = round(price + (2.5 * risk), 5)
            return {
                "strategy": "SLINGSHOT_PULLBACK_REENTRY",
                "direction": "BUY",
                "entry_price": price,
                "stop_loss": sl,
                "take_profit": tp,
                "timing_mode": TimingMode.BAR_CLOSE,
                "confidence": 0.80,
                "reason": f"Slingshot pullback in bullish trend (H1={h1_trend or 'N/A'}). Discounted entry near {price}.",
            }
        elif features["trend"] == "BEARISH" and features["rsi"] > 58:
            # Demo SELL book was 11W/21L -$22.42 when fading rallies without H1 downtrend confirmation.
            if h1_trend and h1_trend != "BEARISH":
                logger.info(f"[{symbol}] SLINGSHOT veto: SELL bounce requires H1 BEARISH trend (got {h1_trend})")
                return None
            if not features.get("bearish_rejection", True):
                logger.info(f"[{symbol}] SLINGSHOT veto: SELL bounce lacks closed bearish rejection candle")
                return None
            # Bearish trend rallying into resistance, slingshot short
            sl = round(features["recent_high"] + (0.3 * atr), 5)
            risk = max(sl - price, 0.5 * atr)
            tp = round(price - (2.5 * risk), 5)
            return {
                "strategy": "SLINGSHOT_PULLBACK_REENTRY",
                "direction": "SELL",
                "entry_price": price,
                "stop_loss": sl,
                "take_profit": tp,
                "timing_mode": TimingMode.BAR_CLOSE,
                "confidence": 0.80,
                "reason": f"Slingshot bounce into resistance in bearish trend (H1={h1_trend or 'N/A'}). Entry near {price}.",
            }
        return None

    @staticmethod
    def _binance_paper_book_equity() -> Optional[float]:
        """Paper-book equity when Binance runs paper (paper-parallel or paper mode).

        Paper candidates fill in the local paper book, so size them from it,
        not from the live wallet (0 in paper) or BINANCE_FALLBACK_EQUITY.
        Returns None when Binance is live, or no paper book exists.
        """
        from backend.services.trading_mode import (
            BINANCE_PAPER_SESSION_ID,
            TradingMode,
            binance_paper_parallel_enabled,
            get_trading_mode,
        )

        if not (binance_paper_parallel_enabled() or get_trading_mode() != TradingMode.LIVE):
            return None
        try:
            from backend.services.unified_trading import UnifiedTrading

            pf = UnifiedTrading().get_paper_portfolio(
                BINANCE_PAPER_SESSION_ID if binance_paper_parallel_enabled() else None
            ) or {}
            eq = float(pf.get("equity") or pf.get("cash") or 0.0)
            return eq if eq > 0 else None
        except Exception as err:
            logger.debug("paper book equity lookup failed: %s", err)
            return None

    def _resolve_equity(self, broker: str) -> float:
        """Live account equity for risk sizing. Conservative fallback, never $10k on a live book."""
        if broker == "ctrader":
            return float(self._account_equity())
        cached = self._equity_cache.get(broker)
        if cached is not None:
            return cached
        paper_eq = self._binance_paper_book_equity()
        if paper_eq is not None:
            self._equity_cache[broker] = paper_eq
            return paper_eq
        fallback = float(os.getenv("BINANCE_FALLBACK_EQUITY", "150"))
        equity = 0.0
        try:
            bal = binance_futures_broker.get_balance() or {}
            equity = float(bal.get("equity") or bal.get("balance") or 0.0)
        except Exception as err:
            logger.warning(
                "Live equity lookup failed for %s (%s); falling back to $%.0f",
                broker, err, fallback,
            )
            self._equity_cache[broker] = fallback
            return fallback
        if equity > 0:
            self._equity_cache[broker] = equity
            return equity
        logger.warning(
            "Live equity unavailable for %s (got %s); falling back to $%.0f",
            broker, equity, fallback,
        )
        self._equity_cache[broker] = fallback
        return fallback

    # ── Sizing Calculator ───────────────────────────────────────────────────
    def _ctrader_risk_based_max_lots(
        self,
        symbol: str,
        entry_price: float,
        stop_distance: float,
        risk_amount: float,
    ) -> float:
        """Derive lot cap from max risk USD / (stop_distance * contract_value_per_lot).

        Replaces flat CTRADER_MAX_LOTS=0.20 so ETH and BTC receive comparable
        dollar risk per R, while keeping CTRADER_HARD_MAX_LOTS (default 1.0)
        as a hard safety ceiling.
        """
        hard_ceiling = float(os.getenv("CTRADER_HARD_MAX_LOTS", "1.0") or 10.0)
        max_stop_usd = float(os.getenv("CTRADER_MAX_STOP_USD", "0") or 0.0)
        if max_stop_usd > 0 and risk_amount > 0:
            max_risk_usd = min(risk_amount, max_stop_usd)
        elif max_stop_usd > 0:
            max_risk_usd = max_stop_usd
        else:
            max_risk_usd = risk_amount
        if max_risk_usd <= 0 or stop_distance <= 0:
            return hard_ceiling
        try:
            units_fn = getattr(ctrader_service, "units_per_lot", None)
            spec = ctrader_service.get_symbol_specification(symbol) or {}
            units_val = (
                float(units_fn(symbol))
                if callable(units_fn)
                else float(spec.get("lot_size") or 1.0)
            )
            rate_fn = getattr(ctrader_service, "quote_to_usd_rate", None)
            raw_rate = rate_fn(symbol, entry_price) if callable(rate_fn) else 1.0
            rate_val = (
                float(raw_rate)
                if isinstance(raw_rate, (int, float))
                and not isinstance(raw_rate, bool)
                and raw_rate > 0
                else 1.0
            )
            contract_val = units_val * rate_val
            if contract_val > 0:
                return min(max_risk_usd / (stop_distance * contract_val), hard_ceiling)
        except Exception:
            pass
        return hard_ceiling

    def _calculate_size(self, symbol: str, entry_price: float, stop_loss: float, broker: str, strategy: Optional[str] = None) -> Dict[str, Any]:
        """Compute exact lot / quantity sizing from live equity and the candidate stop."""
        equity = self._resolve_equity(broker)
        override_pct = self._strategy_risk_pct_override(strategy) if broker == "ctrader" else None
        risk_pct = override_pct if override_pct is not None else self.timing_config.get("default_risk_pct", 0.5)
        risk_amount = (equity * risk_pct) / 100.0
        stop_distance = abs(float(entry_price) - float(stop_loss or 0.0))

        if broker == "ctrader":
            spec = ctrader_service.get_symbol_specification(symbol)
            asset = classify_symbol(symbol)
            raw_lots_before_min = None
            min_lots_used = 0.01
            if asset == "crypto":
                units = float(spec.get("lot_size") or 1.0)
                lots = risk_amount / max(stop_distance * units, 1e-9)
                raw_lots_before_min = lots
                lot_cents = float(ctrader_service.lot_size_cents(symbol) or 100.0)
                min_vol = float(ctrader_service.min_volume_cents(symbol) or 1.0)
                step_vol = float(ctrader_service.step_volume_cents(symbol) or 1.0)
                min_lots = (min_vol / lot_cents) if lot_cents else 0.01
                min_lots_used = min_lots
                step_lots = (step_vol / lot_cents) if lot_cents else min_lots
                lots = max(min_lots, lots)
                if step_lots > 0:
                    lots = round(round(lots / step_lots) * step_lots, 8)
                risk_cap_lots = self._ctrader_risk_based_max_lots(
                    symbol, entry_price, stop_distance, risk_amount
                )
                if risk_cap_lots > 0:
                    lots = min(lots, risk_cap_lots)
                    if step_lots > 0:
                        lots = max(min_lots, round(int(lots / step_lots + 1e-9) * step_lots, 8))
                stop_pips = stop_distance / max(float(spec.get("pip_size") or 1.0), 1e-9)
            else:
                pip_size = spec.get("pip_size", 0.0001)
                stop_pips = max(stop_distance / pip_size, 5.0)

                # pip_value for 1.0 standard lot
                calc_1lot = ctrader_service.calculate_pip_margin(symbol, 1.0, entry_price, 100.0, "USD")
                pip_val_1lot = calc_1lot.get("pip_value", 10.0)

                # lots = risk_amount / (stop_pips * pip_val_1lot)
                raw_lots_before_min = risk_amount / max(stop_pips * pip_val_1lot, 0.1)
                lots = round(raw_lots_before_min, 2)
                if asset == "metal":
                    metal_cap = float(self.execution_config.get("max_metal_lots") or 0.01)
                    lots = min(lots, metal_cap)
                lots = max(0.01, min(lots, 10.0))

            calc_final = ctrader_service.calculate_pip_margin(symbol, lots, entry_price, 100.0, "USD")
            actual_stop_usd = round(risk_amount, 2)
            try:
                units_fn = getattr(ctrader_service, "units_per_lot", None)
                units_val = float(units_fn(symbol)) if callable(units_fn) else 100_000.0
                rate_fn = getattr(ctrader_service, "quote_to_usd_rate", None)
                raw_rate = rate_fn(symbol, entry_price) if callable(rate_fn) else 1.0
                rate_val = float(raw_rate) if isinstance(raw_rate, (int, float)) and not isinstance(raw_rate, bool) and raw_rate > 0 else 1.0
                if isinstance(units_val, float) and units_val > 0 and stop_distance > 0:
                    actual_stop_usd = round(lots * units_val * stop_distance * rate_val, 2)
            except Exception:
                actual_stop_usd = round(risk_amount, 2)
            skip_reason = None
            if (
                override_pct is not None
                and raw_lots_before_min is not None
                and raw_lots_before_min < min_lots_used
                and equity > 0
            ):
                min_vol_risk_pct = (actual_stop_usd / equity) * 100.0
                max_min_vol_pct = float(os.getenv("STRATEGY_MIN_VOL_MAX_RISK_PCT", "0.75") or 0.75)
                if min_vol_risk_pct > max_min_vol_pct:
                    skip_reason = (
                        f"MIN_VOL_RISK_CAP — {strategy} min_lots={min_lots_used} "
                        f"risk=${actual_stop_usd:.2f} ({min_vol_risk_pct:.2f}%) > {max_min_vol_pct:.2f}%"
                    )
            return {
                "lots": lots,
                "quantity": lots,
                "stop_pips": round(stop_pips, 1),
                "risk_usd": round(risk_amount, 2),
                "risk_pct": round(risk_pct, 3),
                "actual_stop_usd": actual_stop_usd,
                "margin_required": calc_final.get("required_margin", 0.0),
                "pip_value": calc_final.get("pip_value", 0.0),
                "skip_reason": skip_reason,
            }
        else:
            # Size from the candidate's own stop. Tiny epsilon only to avoid divide-by-zero.
            price_dist = stop_distance if stop_distance > 0 else max(abs(entry_price) * 1e-6, 1e-9)
            qty = round(risk_amount / price_dist, 4)
            qty = max(0.001, min(qty, 100.0))
            return {
                "lots": qty,
                "quantity": qty,
                "stop_pips": 0,
                "risk_usd": round(risk_amount, 2),
                "margin_required": round((qty * entry_price) / 20.0, 2),  # assume 20x leverage
                "pip_value": 0.0,
            }

    # ── Market Scanning Execution ───────────────────────────────────────────
    async def scan_markets(self, universe: Optional[List[str]] = None, timeframe: str = "M5") -> List[Dict[str, Any]]:
        """Scan specified market universe and produce trade candidate signals."""
        from backend.services.sentry_state import is_trading_allowed
        if not is_trading_allowed():
            logger.warning("Market scan skipped: trading is halted by sentry")
            return []

        if not universe:
            universe = [
                # Forex Majors
                "EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF", "NZDUSD",
                # Forex Crosses
                "EURGBP", "EURJPY", "GBPJPY", "EURAUD", "GBPAUD", "NZDJPY", "CHFJPY", "AUDJPY", "CADJPY",
                # Metals
                "XAUUSD", "XAGUSD",
                # Crypto
                "BTCUSDT", "ETHUSDT", "SOLUSDT",
            ]
        else:
            universe = list(universe)
        if ctrader_crypto_enabled() and (
            not self.execution_config.get("forex_only") or ctrader_crypto_orders_allowed()
        ):
            extra = [s for s in accepted_ctrader_crypto_symbols() if s not in universe]
            if extra:
                universe = list(universe) + extra
        universe = ctrader_service.order_symbols_for_scan(universe)

        self._equity_cache.clear()
        self._prune_terminal_candidates()

        candidates_generated = []
        now_ts = int(time.time())
        self.prune_candidates(now_ts)

        for sym in universe:
            try:
                if self.is_symbol_cooling_down(sym):
                    logger.info(
                        f"[{sym}] Skipping candidate generation — symbol is in post-loss cooldown"
                    )
                    continue
                asset_class = classify_symbol(sym)
                if asset_class == "metal" and not self.execution_config.get("include_metals"):
                    continue
                if self.execution_config.get("forex_only") and asset_class == "crypto":
                    if not (ctrader_crypto_orders_allowed() and is_ic_crypto_symbol(sym)):
                        continue
                broker = broker_for_scan_symbol(sym)
                block = entry_block_reason(broker, sym)
                if block:
                    logger.info(f"[{sym}] scan skip: {block}")
                    continue
                if broker == "ctrader" and self._ctrader_venue_closed(sym):
                    continue
                if broker == "ctrader" and self._ctrader_entry_cutoff(sym):
                    continue
                if self._is_fx_session_blocked(sym, broker):
                    logger.info(f"[{sym}] scan skip: FX/metal session blocked in UTC dead zone")
                    continue

                # Ingest bars
                if broker == "ctrader":
                    bars = await asyncio.to_thread(
                        ctrader_service.get_trendbars, sym, timeframe, count=40
                    )
                else:
                    bars = await binance_market_data.get_klines(
                        sym, interval=tf_to_binance_interval(timeframe), limit=40
                    )

                features = self._compute_features(bars)
                if not features:
                    logger.warning(
                        f"Skipping {sym}: only {len(bars or [])} bars returned, "
                        f"need {self.MIN_FEATURE_BARS}"
                    )
                    continue
                await self._attach_stop_atr(sym, broker, features)

                # BAR_CLOSE strategies (e.g. SLINGSHOT) must not evaluate the forming bar.
                # cTrader get_trendbars() already returns only closed candles;
                # Binance klines include the currently forming candle as bars[-1].
                closed_features = None
                if broker == "ctrader":
                    closed_features = features
                elif bars and len(bars) > self.MIN_FEATURE_BARS:
                    closed_features = self._compute_features(bars[:-1])
                    if closed_features is not None:
                        if "stop_atr" in features:
                            closed_features["stop_atr"] = features["stop_atr"]
                        if "stop_timeframe" in features:
                            closed_features["stop_timeframe"] = features["stop_timeframe"]
                        if "h1_trend" in features:
                            closed_features["h1_trend"] = features["h1_trend"]
                        for _hk in ("h1_ema200", "h1_ema480", "h1_atr14", "h1_atr_pct", "h1_htf_bar_ts"):
                            if _hk in features:
                                closed_features[_hk] = features[_hk]

                # Evaluate strategies in order of priority
                evaluators = [
                    self._evaluate_momentum,
                    self._evaluate_fade,
                    self._evaluate_straddle,
                    self._evaluate_donchian_h1,
                    self._evaluate_slingshot,
                ]

                for ev in evaluators:
                    if ev == self._evaluate_slingshot:
                        if closed_features is None:
                            continue
                        raw_signal = ev(sym, closed_features, broker)
                    else:
                        raw_signal = ev(sym, features, broker)
                    if raw_signal:
                        strat_block = entry_block_reason(broker, sym, raw_signal.get("strategy"))
                        if strat_block:
                            logger.info(f"[{sym}] scan skip: {strat_block}")
                            continue  # next strategy may still qualify
                        if broker == "ctrader":
                            _htf_feats = closed_features if ev == self._evaluate_slingshot else features
                            htf_veto = self._evaluate_htf_filter(
                                sym,
                                str(raw_signal.get("strategy") or ""),
                                str(raw_signal.get("direction") or ""),
                                _htf_feats or features,
                            )
                            if htf_veto:
                                continue
                        # JM_3STATE regime filter (SHADOW / LOG ONLY): log what Bear/Neutral
                        # would have done to SLINGSHOT_PULLBACK_REENTRY BUY. Never blocks.
                        if (
                            str(raw_signal.get("strategy") or "") == "SLINGSHOT_PULLBACK_REENTRY"
                            and str(raw_signal.get("direction") or "").upper() == "BUY"
                        ):
                            try:
                                from backend.services.jm_regime_service import jm_regime_service

                                jm_regime_service.log_slingshot_shadow_decision(
                                    symbol=sym,
                                    direction="BUY",
                                    broker=broker,
                                    entry_price=raw_signal.get("entry_price"),
                                )
                            except Exception as _jm_err:
                                logger.debug("JM_REGIME_SHADOW log skipped: %s", _jm_err)
                        if broker == "ctrader":
                            sl, tp = CTraderService.clamp_protective_prices(
                                sym,
                                raw_signal["entry_price"],
                                raw_signal.get("stop_loss"),
                                raw_signal.get("take_profit"),
                                direction=raw_signal.get("direction"),
                            )
                            # P0: veto geometry the broker clamp deformed into a
                            # 1:1 (or worse) coin-flip instead of executing it.
                            validated = CTraderService.validate_protective_geometry(
                                sym,
                                raw_signal["entry_price"],
                                raw_signal.get("stop_loss"),
                                raw_signal.get("take_profit"),
                                sl,
                                tp,
                                direction=raw_signal.get("direction"),
                            )
                            if validated is None:
                                continue  # next strategy may produce valid geometry
                            raw_signal["stop_loss"], raw_signal["take_profit"] = validated

                        # P1: Kronos + heuristic timing gate. Shadow mode logs
                        # and annotates the candidate; enforce mode blocks.
                        # Gate the *strategy* side first; invert after approval
                        # so Kronos cannot veto the empirically-winning flip.
                        gate_result = None
                        if broker == "ctrader" and self._fx_gate_mode() != "off":
                            try:
                                gate_result = await self._fx_timing_gate(
                                    sym,
                                    raw_signal["direction"],
                                    raw_signal["confidence"],
                                    bars,
                                )
                            except Exception as err:
                                logger.debug(f"FX gate error for {sym}: {err}")
                            if (
                                gate_result is not None
                                and gate_result.action == "veto"
                                and self._fx_gate_mode() == "enforce"
                            ):
                                logger.info(f"[{sym}] FX gate ACTIVE VETO: {gate_result.reasoning}")
                                continue

                        if self._should_invert_ctrader_fx_side(broker, sym):
                            inverted = self.apply_ctrader_fx_side_invert(sym, raw_signal)
                            if inverted is None:
                                continue
                            raw_signal = inverted

                        size_data = self._calculate_size(
                            sym,
                            raw_signal["entry_price"],
                            raw_signal["stop_loss"],
                            broker,
                            strategy=raw_signal.get("strategy"),
                        )
                        if (size_data or {}).get("skip_reason"):
                            logger.info(f"[{sym}] scan skip: {size_data['skip_reason']}")
                            continue
                        da_mult = self._devils_advocate_size_mult(sym, raw_signal["direction"])
                        if da_mult < 1.0 and size_data:
                            size_data = apply_size_mult(size_data, da_mult)
                        max_stop_usd = float(os.getenv("CTRADER_MAX_STOP_USD", "0") or 0.0)
                        actual_stop = float((size_data or {}).get("actual_stop_usd") or 0.0)
                        if broker == "ctrader" and max_stop_usd > 0 and actual_stop > max_stop_usd:
                            logger.info(
                                f"[{sym}] scan skip: STOP_RISK_CAP — actual stop ${actual_stop:.2f} "
                                f"> max ${max_stop_usd:.2f}"
                            )
                            continue
                        funding_meta = None
                        if broker == "binance_futures":
                            funding_rate = await fetch_funding_rate(sym)
                            funding_meta = evaluate_funding_filter(
                                direction=raw_signal["direction"],
                                funding_rate=funding_rate,
                            )
                            if funding_meta.get("action") == "veto":
                                logger.info(
                                    "[%s] FUNDING FILTER VETO: %s",
                                    sym, funding_meta.get("reason"),
                                )
                                continue
                            if funding_meta.get("action") == "size_down":
                                size_data = apply_size_mult(
                                    size_data, float(funding_meta.get("size_mult") or 1.0),
                                )
                            elif funding_meta.get("would_action") in {"veto", "size_down"}:
                                logger.info(
                                    "[%s] FUNDING FILTER shadow: %s",
                                    sym, funding_meta.get("reason"),
                                )

                        # Timing window parameters
                        timing_mode = raw_signal["timing_mode"]
                        if timing_mode == TimingMode.PRE_EVENT:
                            earliest = now_ts
                            latest = now_ts + (self.timing_config["pre_event_window_min"] * 60)
                        elif timing_mode == TimingMode.POST_REACTION:
                            earliest = now_ts + (self.timing_config["post_reaction_delay_min"] * 60)
                            latest = earliest + (self.timing_config["post_reaction_window_min"] * 60)
                        else:
                            earliest = now_ts
                            latest = now_ts + 900  # 15 minutes default validity

                        candidate = {
                            "id": f"sig-{uuid.uuid4().hex[:8]}",
                            "symbol": sym,
                            "broker": broker,
                            "strategy": raw_signal["strategy"],
                            "direction": raw_signal["direction"],
                            "entry_price": raw_signal["entry_price"],
                            "stop_loss": raw_signal["stop_loss"],
                            "take_profit": raw_signal["take_profit"],
                            "timing_mode": timing_mode,
                            "status": CandidateStatus.PENDING if earliest > now_ts else CandidateStatus.READY,
                            "confidence": raw_signal["confidence"],
                            "reason": raw_signal["reason"],
                            "original_direction": raw_signal.get("original_direction"),
                            "side_inverted": bool(raw_signal.get("side_inverted")),
                            "features": features,
                            "sizing": size_data,
                            "funding_filter": funding_meta,
                            "fx_gate": (
                                {
                                    "action": gate_result.action,
                                    "shadow_veto": gate_result.is_shadow_veto,
                                    "reasoning": gate_result.reasoning[:300],
                                }
                                if gate_result is not None
                                else None
                            ),
                            "earliest_exec_at": earliest,
                            "latest_exec_at": latest,
                            "created_at": datetime.now(timezone.utc).isoformat(),
                        }

                        # Cross-scan admission: refuse live twins (same
                        # strategy or any strategy on this symbol+direction),
                        # an open book position, portfolio-risk overflow, and
                        # Binance one-per-symbol / max-positions. No await
                        # between check and insert so concurrent scans cannot
                        # interleave here.
                        if self._is_shadow_candidate(
                            str(raw_signal.get("strategy") or ""),
                            raw_signal.get("direction"),
                            sym,
                        ):
                            self._record_shadow_signal(
                                sym,
                                raw_signal,
                                now_ts,
                                broker=broker,
                                size_data=size_data,
                                source="live_scan",
                            )
                            if raw_signal.get("strategy") == "DONCHIAN_H1_BREAKOUT":
                                self._mark_donchian_h1_fired(sym, raw_signal.get("h1_bar_ts"))
                            logger.info(
                                f"[{sym}] shadow-only candidate logged "
                                f"({raw_signal.get('strategy')} {raw_signal.get('direction')}); "
                                "not queueing for live execution"
                            )
                            continue

                        refuse = self._refuse_new_candidate_reason(
                            symbol=sym,
                            broker=broker,
                            strategy=raw_signal["strategy"],
                            direction=raw_signal["direction"],
                            risk_usd=float((size_data or {}).get("risk_usd") or 0.0),
                            check_recent_executed=True,
                        )
                        if refuse:
                            logger.info(f"[{sym}] scan skip: {refuse}")
                            continue

                        self.candidates[candidate["id"]] = candidate
                        try:
                            # SHADOW_LIMIT_PULLBACK (phase a, shadow only): approved live
                            # candidate -> pending shadow limit order. Never affects trading.
                            from backend.services.shadow_limit_pullback import schedule_record as _slp_record
                            _slp_record(
                                symbol=sym,
                                strategy=str(raw_signal.get("strategy") or ""),
                                direction=str(raw_signal.get("direction") or ""),
                                signal_price=raw_signal.get("entry_price"),
                                stop_loss=raw_signal.get("stop_loss"),
                                take_profit=raw_signal.get("take_profit"),
                                broker=broker,
                                signal_time=datetime.fromtimestamp(int(now_ts), tz=timezone.utc),
                                bar_ts=raw_signal.get("h1_bar_ts") or raw_signal.get("bar_ts"),
                                approval="candidate_queued",
                            )
                        except Exception as _slp_err:
                            logger.debug(f"[{sym}] shadow limit pullback skipped: {_slp_err}")
                        if raw_signal.get("strategy") == "DONCHIAN_H1_BREAKOUT":
                            self._mark_donchian_h1_fired(sym, raw_signal.get("h1_bar_ts"))
                        candidates_generated.append(candidate)
                        break  # 1 candidate per symbol per scan run

            except Exception as err:
                logger.warning(f"Error scanning {sym}: {err}")

        return candidates_generated

    # ── News & Macro Scanning Execution ─────────────────────────────────────
    async def scan_news_and_events(self, lookahead_minutes: int = 60) -> List[Dict[str, Any]]:
        """Correlate economic events and news sentiment to propose news-triggered trade setups."""
        from backend.services.sentry_state import is_trading_allowed
        if not is_trading_allowed():
            logger.warning("News scan skipped: trading is halted by sentry")
            return []

        from backend.routes.news import get_economic_calendar, get_news_feed, get_market_sentiment

        self._equity_cache.clear()
        self._prune_terminal_candidates()

        news_candidates = []
        try:
            cal_res = await get_economic_calendar()
            await get_news_feed()
            await get_market_sentiment()

            if cal_res.get("is_mock"):
                logger.info("Skipping macro scan: economic calendar returned mock fallback data")
                return []

            events = cal_res.get("events", [])
            high_impact = [
                e for e in events
                if str(e.get("impact") or "").lower() == "high" and not e.get("is_mock")
            ]

            pre_arm_min = float(os.getenv("MACRO_PRE_ARM_MIN", "2"))
            post_max_min = float(os.getenv("MACRO_POST_EVENT_MAX_MIN", "30"))
            max_news_cands = max(1, int(os.getenv("MACRO_MAX_CANDIDATES_PER_SCAN", "3")))

            # Check for major-currency catalysts inside the active UTC release window.
            # Unmapped currencies are skipped instead of becoming a gold trade.
            self.prune_candidates()
            for ev in high_impact:
                if len(news_candidates) >= max_news_cands:
                    break
                now_ts = int(time.time())
                ev_ts = ev.get("event_ts")
                if ev_ts is not None:
                    try:
                        elapsed_min = (now_ts - float(ev_ts)) / 60.0
                    except (TypeError, ValueError):
                        continue
                    if elapsed_min < -pre_arm_min or elapsed_min > post_max_min:
                        continue

                curr = str(ev.get("currency") or "USD").upper()
                matched_sym = self.MACRO_CURRENCY_PAIRS.get(curr)
                if not matched_sym:
                    logger.info(
                        "Skipping macro event %s (%s): no FX pair mapping",
                        ev.get("event"),
                        curr,
                    )
                    continue
                if self.is_symbol_cooling_down(matched_sym):
                    logger.info(f"[{matched_sym}] news scan skip: symbol in post-loss cooldown")
                    continue
                macro_block = entry_block_reason("ctrader", matched_sym, "MACRO_EVENT_POST_REACTION")
                if macro_block:
                    logger.info(f"[{matched_sym}] news scan skip: {macro_block}")
                    continue
                if self._ctrader_venue_closed(matched_sym) or self._ctrader_entry_cutoff(matched_sym):
                    continue
                # One live macro candidate per symbol: keying on the event name
                # let 3 same-hour USD events arm 3 identical EURUSD candidates.
                already = any(
                    c.get("strategy") == "MACRO_EVENT_POST_REACTION"
                    and c.get("symbol") == matched_sym
                    and c.get("status") in LIVE_CANDIDATE_STATUSES
                    for c in self.candidates.values()
                )
                if already:
                    continue

                bars = await asyncio.to_thread(
                    ctrader_service.get_trendbars, matched_sym, "M5", count=30
                )
                features = self._compute_features(bars)
                if not features:
                    logger.warning(
                        f"Skipping macro candidate for {matched_sym}: insufficient bars"
                    )
                    continue
                await self._attach_stop_atr(matched_sym, "ctrader", features)
                m5_trend = features.get("trend")
                if m5_trend not in ("BULLISH", "BEARISH"):
                    logger.info(f"[{matched_sym}] news scan skip: M5 trend is NEUTRAL")
                    continue
                direction = "BUY" if m5_trend == "BULLISH" else "SELL"
                h1_trend = features.get("h1_trend")
                if (direction == "BUY" and h1_trend == "BEARISH") or (
                    direction == "SELL" and h1_trend == "BULLISH"
                ):
                    logger.info(
                        f"[{matched_sym}] news scan skip: {direction} conflicts with H1 {h1_trend}"
                    )
                    continue
                rsi_val = float(features.get("rsi") or 50.0)
                if (direction == "BUY" and rsi_val < 50.0) or (
                    direction == "SELL" and rsi_val > 50.0
                ):
                    logger.info(
                        f"[{matched_sym}] news scan skip: {direction} lacks RSI confirmation ({rsi_val})"
                    )
                    continue
                entry = features["last_close"]
                sig_atr = float(features.get("atr") or 0.0)
                ema_slow = float(features.get("ema_slow") or entry)
                if sig_atr > 0 and abs(entry - ema_slow) < 0.25 * sig_atr:
                    logger.info(
                        f"[{matched_sym}] news scan skip: insufficient post-event displacement"
                    )
                    continue
                atr = self.stop_atr(features)
                # Protection must sit on the correct side of entry. A short with
                # a stop below and a target above is an inverted bracket that
                # never caps the loss.
                if direction == "BUY":
                    sl = round(entry - (1.2 * atr), 5)
                    tp = round(entry + (2.4 * atr), 5)
                else:
                    sl = round(entry + (1.2 * atr), 5)
                    tp = round(entry - (2.4 * atr), 5)
                natural_sl, natural_tp = sl, tp
                sl, tp = CTraderService.clamp_protective_prices(
                    matched_sym, entry, sl, tp, direction=direction
                )
                validated = CTraderService.validate_protective_geometry(
                    matched_sym, entry, natural_sl, natural_tp, sl, tp,
                    direction=direction,
                )
                if validated is None:
                    continue
                sl, tp = validated
                raw_macro = {
                    "direction": direction,
                    "entry_price": entry,
                    "stop_loss": sl,
                    "take_profit": tp,
                    "reason": f"High Impact Macro Event: '{ev.get('event')}' ({ev.get('currency')}). Post-reaction momentum window armed.",
                }
                if self._should_invert_ctrader_fx_side("ctrader", matched_sym):
                    inverted = self.apply_ctrader_fx_side_invert(matched_sym, raw_macro)
                    if inverted is None:
                        continue
                    raw_macro = inverted
                    direction = raw_macro["direction"]
                    sl = raw_macro["stop_loss"]
                    tp = raw_macro["take_profit"]
                size_data = self._calculate_size(matched_sym, entry, sl, "ctrader")

                base_ts = max(now_ts, int(float(ev_ts))) if ev_ts is not None else now_ts
                earliest_exec = base_ts + (self.timing_config["post_reaction_delay_min"] * 60)
                latest_exec = earliest_exec + (self.timing_config["post_reaction_window_min"] * 60)
                candidate = {
                    "id": f"sig-news-{uuid.uuid4().hex[:8]}",
                    "symbol": matched_sym,
                    "broker": "ctrader",
                    "strategy": "MACRO_EVENT_POST_REACTION",
                    "direction": direction,
                    "entry_price": entry,
                    "stop_loss": sl,
                    "take_profit": tp,
                    "timing_mode": TimingMode.POST_REACTION,
                    "status": CandidateStatus.PENDING,
                    "confidence": 0.85,
                    "reason": raw_macro["reason"],
                    "original_direction": raw_macro.get("original_direction"),
                    "side_inverted": bool(raw_macro.get("side_inverted")),
                    "features": features,
                    "sizing": size_data,
                    "earliest_exec_at": earliest_exec,
                    "latest_exec_at": latest_exec,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
                if self._is_shadow_candidate("MACRO_EVENT_POST_REACTION", direction, matched_sym):
                    self._record_shadow_signal(
                        matched_sym,
                        {**raw_macro, "strategy": "MACRO_EVENT_POST_REACTION", "confidence": 0.85},
                        now_ts,
                        broker="ctrader",
                        size_data=size_data,
                        source="news_scan",
                    )
                    logger.info(
                        f"[{matched_sym}] shadow-only macro candidate logged "
                        f"(MACRO_EVENT_POST_REACTION {direction}); not queueing for live execution"
                    )
                    continue
                refuse = self._refuse_new_candidate_reason(
                    symbol=matched_sym,
                    broker="ctrader",
                    strategy="MACRO_EVENT_POST_REACTION",
                    direction=direction,
                    risk_usd=float((size_data or {}).get("risk_usd") or 0.0),
                    check_recent_executed=True,
                )
                if refuse:
                    logger.info(f"[{matched_sym}] news scan skip: {refuse}")
                    continue
                self.candidates[candidate["id"]] = candidate
                news_candidates.append(candidate)

        except Exception as e:
            logger.error(f"Error during scan_news_and_events: {e}")

        return news_candidates

    # ── Ready for Execution Queue ───────────────────────────────────────────
    def get_ready_signals(
        self,
        current_ts: Optional[int] = None,
        *,
        broker: Optional[str] = None,
        forex_only: bool = False,
        limit: Optional[int] = None,
        enforce_ctrader_position_cap: bool = True,
    ) -> List[Dict[str, Any]]:
        """Return signals whose timing window is currently open and valid."""
        if not current_ts:
            current_ts = int(time.time())
        self._prune_terminal_candidates(current_ts)

        ready = []
        for cid, cand in list(self.candidates.items()):
            # Check expiration
            if current_ts > cand["latest_exec_at"]:
                if cand["status"] in [CandidateStatus.PENDING, CandidateStatus.READY]:
                    cand["status"] = CandidateStatus.EXPIRED
                continue

            # Check timing window
            if cand["earliest_exec_at"] <= current_ts <= cand["latest_exec_at"]:
                if cand["status"] == CandidateStatus.PENDING:
                    cand["status"] = CandidateStatus.READY
                if cand["status"] == CandidateStatus.READY:
                    if self._is_shadow_candidate(
                        str(cand.get("strategy") or ""),
                        cand.get("direction"),
                        cand.get("symbol"),
                    ):
                        cand["status"] = CandidateStatus.CANCELLED
                        cand["cancel_reason"] = "shadow_strategy"
                        continue
                    if float(cand.get("reject_cooldown_until") or 0) > current_ts:
                        continue
                    ready.append(cand)

        self.prune_candidates(current_ts)
        if broker:
            ready = [c for c in ready if c.get("broker") == broker.lower()]
        if forex_only or self.execution_config.get("forex_only"):
            ready = [c for c in ready if self._is_ctrader_forex_candidate(c)]
        cap = int(self.execution_config.get("max_same_base") or 0)
        if cap > 0:
            base_counts = self._open_ctrader_base_counts()
            limited: List[Dict[str, Any]] = []
            for cand in ready:
                base = self._symbol_base(str(cand.get("symbol") or ""))
                used = base_counts.get(base, 0)
                if used >= cap:
                    continue
                limited.append(cand)
                base_counts[base] = used + 1
            ready = limited

        # Net currency exposure cap (base AND quote side), simulated
        # incrementally so a ready batch cannot itself form a cluster.
        fx_cap = float(self.execution_config.get("max_currency_exposure") or 0)
        if fx_cap > 0:
            exposure = self._open_ctrader_currency_exposure()
            fx_limited: List[Dict[str, Any]] = []
            for cand in ready:
                sym = str(cand.get("symbol") or "").upper()
                side = str(cand.get("direction") or "").upper()
                if len(sym) < 6:
                    fx_limited.append(cand)
                    continue
                sign = 1.0 if side == "BUY" else -1.0
                base, quote = sym[:3], sym[3:6]
                blocked = False
                for curr, delta in ((base, sign), (quote, -sign)):
                    current = exposure.get(curr, 0.0)
                    if abs(current) >= fx_cap and abs(current + delta) > abs(current):
                        blocked = True
                        break
                if blocked:
                    logger.info(
                        f"[{sym}] currency exposure cap: {side} would push "
                        f"{base}/{quote} past net {fx_cap}"
                    )
                    continue
                exposure[base] = exposure.get(base, 0.0) + sign
                exposure[quote] = exposure.get(quote, 0.0) - sign
                fx_limited.append(cand)
            ready = fx_limited

        ready.sort(key=lambda c: float(c.get("confidence") or 0), reverse=True)

        if self.execution_config.get("one_position_per_symbol"):
            if self._ctrader_is_hedging():
                open_inst_sides = self._open_ctrader_instrument_sides()
                ready = [
                    c for c in ready
                    if (
                        self._ctrader_instrument_key(str(c.get("symbol", "")).upper()),
                        self._normalize_direction(c.get("direction")),
                    ) not in open_inst_sides
                ]
                seen_pairs: Set[tuple] = set()
                unique: List[Dict[str, Any]] = []
                for cand in ready:
                    sym = str(cand.get("symbol", "")).upper()
                    cside = self._normalize_direction(cand.get("direction"))
                    pair = (self._ctrader_instrument_key(sym), cside)
                    if not sym or pair in seen_pairs:
                        continue
                    seen_pairs.add(pair)
                    unique.append(cand)
                ready = unique
            else:
                open_syms = self._open_ctrader_symbols()
                ready = [c for c in ready if str(c.get("symbol", "")).upper() not in open_syms]
                seen: Set[str] = set()
                unique = []
                for cand in ready:
                    sym = str(cand.get("symbol", "")).upper()
                    if not sym or sym in seen:
                        continue
                    seen.add(sym)
                    unique.append(cand)
                ready = unique

        # Direction-aware book filter: a READY that duplicates an open
        # symbol+direction on its broker must not reach the executor even
        # when one_position_per_symbol is off. An unreadable book drops
        # that broker's READY rows rather than failing open.
        keys_by_broker: Dict[str, Optional[Set[tuple]]] = {}
        filtered_ready: List[Dict[str, Any]] = []
        for cand in ready:
            broker_name = str(cand.get("broker") or "")
            if broker_name not in keys_by_broker:
                keys_by_broker[broker_name] = (
                    self._open_position_keys(broker_name) if broker_name else set()
                )
            keys = keys_by_broker[broker_name]
            if keys is None:
                logger.info(
                    f"[{cand.get('symbol')}] ready skip: {broker_name} book unreadable"
                )
                continue
            side_key = (
                str(cand.get("symbol") or "").upper(),
                self._normalize_direction(cand.get("direction")),
            )
            if side_key in keys or any(
                kside == side_key[1] and same_crypto_perp_leg(ksym, side_key[0])
                for ksym, kside in keys
            ):
                continue
            filtered_ready.append(cand)
        ready = filtered_ready

        if enforce_ctrader_position_cap:
            slots = self._ctrader_execution_slots_remaining()
            if slots <= 0:
                ready = []
            else:
                ready = ready[:slots]

        poll_limit = limit
        if poll_limit is None:
            poll_limit = self.execution_config.get("max_ready_per_poll")
        if poll_limit is not None:
            ready = ready[: max(0, int(poll_limit))]

        return ready

    async def _resolve_mark_price(self, symbol: str, broker: str, fallback: float = 0.0) -> float:
        """Fetch a live quote for paper market fills when no explicit price is set."""
        if fallback and fallback > 0:
            return float(fallback)
        sym = symbol.upper()
        try:
            if broker == "binance_futures":
                tick = await binance_market_data.get_ticker_24h(sym)
                if tick and tick.get("lastPrice"):
                    return float(tick["lastPrice"])
            tick = await binance_market_data.get_ticker_24h(sym)
            if tick and tick.get("lastPrice"):
                return float(tick["lastPrice"])
        except Exception as err:
            logger.warning(f"Could not resolve mark price for {sym}: {err}")
        return 0.0

    @staticmethod
    def _resolve_broker_session(ut: UnifiedTrading, broker: str) -> Optional[str]:
        """Session id that routes to the candidate's own broker.

        place_order() without a session id follows the global default session —
        whatever startup or the trading loop last selected — so a binance_futures
        candidate could fill on an unrelated (e.g. paper) book. Pick explicitly.
        """
        from backend.services.trading_mode import (
            BINANCE_PAPER_SESSION_ID,
            TradingMode,
            binance_paper_parallel_enabled,
            get_trading_mode,
        )

        sessions = [s for s in ut.list_sessions() if s.get("broker") == broker]
        if not sessions:
            return None
        if broker == "binance_futures" and binance_paper_parallel_enabled():
            for s in sessions:
                if s.get("id") == BINANCE_PAPER_SESSION_ID:
                    return s["id"]
        want_live = get_trading_mode() == TradingMode.LIVE
        for s in sessions:
            if (s.get("mode") == "live") == want_live:
                return s.get("id")
        return sessions[0].get("id")

    # ── Execution Dispatcher ────────────────────────────────────────────────
    @staticmethod
    def _ctrader_instrument_key(symbol: Any) -> str:
        """One key per cTrader instrument: ETHUSD / ETHUSDT / ETHUSDC -> ETHUSD."""
        sym = str(symbol or "").upper()
        try:
            from backend.services.ctrader_crypto import map_to_ic_crypto

            mapped = map_to_ic_crypto(sym)
            if mapped:
                return str(mapped).upper()
        except Exception:
            pass
        try:
            norm = ctrader_service.normalize_symbol_name(sym)
            if norm:
                return str(norm).upper()
        except Exception:
            pass
        return sym

    def _execution_lock(self, key: str) -> asyncio.Lock:
        locks = getattr(self, "_exec_locks", None)
        if locks is None:
            locks = {}
            self._exec_locks = locks
        try:
            loop_id = id(asyncio.get_running_loop())
        except RuntimeError:
            loop_id = 0
        return locks.setdefault((loop_id, key), asyncio.Lock())

    @staticmethod
    def _ctrader_is_hedging() -> bool:
        fn = getattr(ctrader_service, "is_hedging_account", None)
        return bool(fn()) if callable(fn) else False

    def _open_ctrader_instrument_sides(self) -> Set[tuple]:
        """Return {(instrument_key, SIDE)} for open cTrader positions."""
        out: Set[tuple] = set()
        try:
            for p in (ctrader_service.get_positions() or []):
                psym = str(p.get("symbol") or "").upper()
                pside = self._normalize_direction(p.get("side") or p.get("direction"))
                if psym and pside:
                    out.add((self._ctrader_instrument_key(psym), pside))
        except Exception:
            pass
        return out

    def _ctrader_instrument_guard(self, cand: Dict[str, Any], key: str) -> Optional[str]:
        """Re-check, under the per-instrument lock, that no position/dispatch exists.

        On a confirmed HEDGED cTrader account, opposite-direction entries on the
        same instrument are allowed; same-direction duplicates remain blocked.
        """
        hedging = self._ctrader_is_hedging()
        cand_side = self._normalize_direction(cand.get("direction"))
        dispatch_key = f"{key}:{cand_side}" if (hedging and cand_side) else key
        recent = getattr(self, "_recent_dispatch", None) or {}
        try:
            guard_sec = float(os.getenv("CTRADER_DISPATCH_GUARD_SEC", "90") or 90)
        except ValueError:
            guard_sec = 90.0
        last = recent.get(dispatch_key)
        if last is not None and guard_sec > 0:
            age = time.monotonic() - last
            if age < guard_sec:
                return (
                    f"DUPLICATE_GUARD — {dispatch_key} order dispatched {age:.1f}s ago; "
                    "duplicate dispatch blocked."
                )
        inst = key.split(":", 1)[-1]
        if hedging and cand_side:
            open_inst_sides = self._open_ctrader_instrument_sides()
            if (inst, cand_side) in open_inst_sides:
                return (
                    f"Already have an open cTrader {cand_side} position in {inst} "
                    f"(alias of {cand.get('symbol')})."
                )
            return None
        try:
            open_keys = {self._ctrader_instrument_key(s) for s in self._open_ctrader_symbols()}
        except Exception:
            open_keys = set()
        if inst in open_keys:
            return f"Already have an open cTrader position in {inst} (alias of {cand.get('symbol')})."
        return None

    async def execute_candidate(self, candidate_id: str, force: bool = False) -> Dict[str, Any]:
        """Serialize execution per instrument so two candidates (e.g. ETHUSD and
        ETHUSDT, or two concurrent HTTP calls) cannot both pass the open-position
        checks and dispatch twice in the same second (13 Dec 02:01, 14 Dec 14:36 CET).
        """
        cand = self.candidates.get(candidate_id)
        if not cand:
            return await self._execute_candidate_impl(candidate_id, force)
        broker = str(cand.get("broker") or "")
        sym = str(cand.get("symbol") or "").upper()
        if broker == "ctrader":
            key = "ctrader:" + self._ctrader_instrument_key(sym)
        elif broker == "binance_futures":
            from backend.services.symbol_aliases import crypto_perp_base

            key = "binance:" + (crypto_perp_base(sym) or sym)
        else:
            return await self._execute_candidate_impl(candidate_id, force)
        async with self._execution_lock(key):
            if (
                broker == "ctrader"
                and not force
                and self.execution_config.get("one_position_per_symbol")
            ):
                guard = self._ctrader_instrument_guard(cand, key)
                if guard:
                    logger.warning(f"[{sym}] execute refused: {guard}")
                    return {
                        "success": False,
                        "skipped": True,
                        "candidate_id": candidate_id,
                        "error": guard,
                    }
            result = await self._execute_candidate_impl(candidate_id, force)
            if broker == "ctrader" and isinstance(result, dict) and result.get("success"):
                recent = getattr(self, "_recent_dispatch", None)
                if recent is None:
                    recent = {}
                    self._recent_dispatch = recent
                cand_side = self._normalize_direction(cand.get("direction"))
                dkey = f"{key}:{cand_side}" if (self._ctrader_is_hedging() and cand_side) else key
                recent[dkey] = time.monotonic()
            elif isinstance(result, dict) and not result.get("success"):
                logger.warning(
                    f"[{sym}] execute_candidate refused "
                    f"(id={candidate_id} strategy={cand.get('strategy')} dir={cand.get('direction')}): "
                    f"{result.get('error') or result.get('reason') or result}"
                )
            return result

    async def _execute_candidate_impl(self, candidate_id: str, force: bool = False) -> Dict[str, Any]:
        """Dispatch candidate trade signal through smart unified broker router."""
        cand = self.candidates.get(candidate_id)
        if not cand:
            return {"success": False, "error": f"Candidate {candidate_id} not found."}

        from backend.services.sentry_state import is_trading_allowed
        if not is_trading_allowed():
            return {"success": False, "error": "Trading halted by sentry."}

        now_ts = int(time.time())
        if not force:
            if now_ts < cand["earliest_exec_at"]:
                return {
                    "success": False,
                    "error": f"Timing window not yet open. Opens in {cand['earliest_exec_at'] - now_ts}s.",
                }
            if now_ts > cand["latest_exec_at"]:
                cand["status"] = CandidateStatus.EXPIRED
                return {"success": False, "error": "Timing window expired."}

        cand_sym = str(cand.get("symbol", "")).upper()
        # Config blocklists apply even with force=True (approved cut, Oct 19).
        block = entry_block_reason(cand.get("broker"), cand_sym, cand.get("strategy"))
        if block:
            cand["status"] = CandidateStatus.CANCELLED
            logger.info(f"[{cand_sym}] execute refused: {block}")
            return {
                "success": False,
                "skipped": True,
                "candidate_id": candidate_id,
                "error": block,
            }
        if self._is_shadow_candidate(
            str(cand.get("strategy") or ""),
            cand.get("direction"),
            cand_sym,
        ):
            cand["status"] = CandidateStatus.CANCELLED
            cand["cancel_reason"] = "shadow_strategy"
            msg = (
                f"SHADOW_ONLY — strategy '{cand.get('strategy')}' "
                f"({cand.get('direction')}) is shadow-only"
            )
            logger.info(f"[{cand_sym}] execute refused: {msg}")
            return {
                "success": False,
                "skipped": True,
                "candidate_id": candidate_id,
                "error": msg,
            }
        if not force and cand.get("broker") == "ctrader" and self._ctrader_venue_closed(cand_sym):
            return {
                "success": False,
                "skipped": True,
                "error": "VENUE_CLOSED — market is closed; not sending IC order.",
            }
        if not force and cand.get("broker") == "ctrader" and self._ctrader_entry_cutoff(cand_sym):
            return {
                "success": False,
                "skipped": True,
                "error": "ENTRY_CUTOFF — too close to venue close / daily break.",
            }
        if not force and cand.get("broker") == "binance_futures":
            funding_meta = evaluate_funding_filter(
                direction=str(cand.get("direction") or ""),
                funding_rate=(cand.get("funding_filter") or {}).get("funding_rate"),
            )
            if funding_meta.get("action") == "veto":
                return {
                    "success": False,
                    "skipped": True,
                    "error": f"FUNDING_FILTER — {funding_meta.get('reason')}",
                }
            if funding_meta.get("action") == "size_down" and cand.get("sizing"):
                cand["sizing"] = apply_size_mult(
                    cand["sizing"], float(funding_meta.get("size_mult") or 1.0),
                )
        if not force:
            prm_block = self._portfolio_risk_manager_breach(cand)
            if prm_block:
                return {
                    "success": False,
                    "skipped": True,
                    "candidate_id": candidate_id,
                    "error": prm_block,
                }
        if not force and self.is_symbol_cooling_down(cand_sym):
            return {
                "success": False,
                "skipped": True,
                "error": f"Symbol {cand_sym} is in post-loss cooldown.",
            }
        reject_until = float(cand.get("reject_cooldown_until") or 0)
        if not force and reject_until > now_ts:
            return {
                "success": False,
                "skipped": True,
                "candidate_id": candidate_id,
                "error": (
                    f"REJECT_COOLDOWN — broker permanently rejected this order; "
                    f"retry in {int(reject_until - now_ts)}s."
                ),
            }

        if self.execution_config.get("forex_only") and cand.get("broker") == "binance_futures":
            return {
                "success": False,
                "error": "Forex-only execution mode: crypto candidates are blocked.",
            }
        if cand.get("broker") == "ctrader":
            if self.execution_config.get("forex_only") and not self._is_ctrader_forex_candidate(cand):
                return {
                    "success": False,
                    "skipped": True,
                    "error": "Forex-only execution mode: candidate is not a cTrader FX pair.",
                }
            if not self._ctrader_execution_slot_available():
                return {
                    "success": False,
                    "error": (
                        f"Max open cTrader positions reached "
                        f"({self.execution_config.get('max_open_ctrader_positions', 10)})."
                    ),
                }
            if self.execution_config.get("one_position_per_symbol"):
                sym = str(cand.get("symbol", "")).upper()
                inst = self._ctrader_instrument_key(sym)
                cside = self._normalize_direction(cand.get("direction"))
                if self._ctrader_is_hedging() and cside:
                    if (inst, cside) in self._open_ctrader_instrument_sides():
                        return {
                            "success": False,
                            "skipped": True,
                            "error": f"Already have an open cTrader {cside} position in {inst} (alias of {sym}).",
                        }
                else:
                    open_syms = self._open_ctrader_symbols()
                    open_keys = {self._ctrader_instrument_key(s) for s in open_syms}
                    if sym in open_syms or inst in open_keys:
                        return {
                            "success": False,
                            "skipped": True,
                            "error": f"Already have an open cTrader position in {inst} (alias of {sym}).",
                        }
            if not self._same_base_slots_available(str(cand.get("symbol") or "")):
                base = self._symbol_base(str(cand.get("symbol") or ""))
                return {
                    "success": False,
                    "skipped": True,
                    "error": (
                        f"Same-base cap reached for {base} "
                        f"({self.execution_config.get('max_same_base', 2)} open)."
                    ),
                }

        if cand.get("broker") == "binance_futures":
            binance_block = self._binance_position_cap_breach(cand_sym)
            if binance_block:
                return {
                    "success": False,
                    "skipped": True,
                    "error": binance_block,
                }

        # After skip gates, invert cTrader FX so same-side / exposure checks
        # see the side we will actually send. In-flight candidates created
        # before this flag still flip once (side_inverted is the lock).
        if cand.get("broker") == "ctrader" and not self._ensure_ctrader_fx_side_invert(cand):
            return {
                "success": False,
                "skipped": True,
                "error": (
                    f"cTrader FX side invert rejected {cand.get('symbol')} "
                    "geometry; not sending IC order."
                ),
            }

        # Same-direction open book: refuse even when one_position_per_symbol
        # is disabled so scans cannot stack a second EURUSD SELL after fill.
        cand_side = self._normalize_direction(cand.get("direction"))
        if cand_side and self._has_open_position(str(cand.get("broker") or ""), cand_sym, cand_side):
            return {
                "success": False,
                "skipped": True,
                "error": (
                    f"Already have an open {cand.get('broker')} "
                    f"{cand_side} position in {cand_sym}."
                ),
            }

        # Portfolio risk budget: live candidate risk (this broker's book) plus
        # the incoming trade must stay under max_portfolio_risk_pct of equity.
        risk_block = self._portfolio_risk_breach(
            str(cand.get("broker") or ""),
            float((cand.get("sizing") or {}).get("risk_usd") or 0.0),
            exclude_id=candidate_id,
        )
        if risk_block:
            return {
                "success": False,
                "skipped": True,
                "error": risk_block,
            }

        # Net currency exposure re-check at execution (the ready queue check
        # ran earlier; positions may have changed since).
        if cand.get("broker") == "ctrader" and not self._currency_exposure_slots_available(
            str(cand.get("symbol") or ""), str(cand.get("direction") or "")
        ):
            return {
                "success": False,
                "skipped": True,
                "error": (
                    f"Currency exposure cap reached for {cand.get('symbol')} "
                    f"(net {self.execution_config.get('max_currency_exposure', 2)} per currency)."
                ),
            }

        # Spread gate: per-asset-class limits (FX default 2.0 unchanged).
        # Gold and crypto CFDs used to inherit the forex 2-pip cap.
        if cand.get("broker") == "ctrader":
            forex_default = float(self.timing_config.get("max_spread_pips") or 2.0)
            max_spread = max_spread_pips_for_symbol(str(cand.get("symbol") or ""), forex_default)
            if max_spread > 0:
                try:
                    spread = ctrader_service.get_spread_pips(str(cand.get("symbol") or ""))
                except Exception:
                    spread = None
                if spread is not None and spread > max_spread:
                    logger.info(
                        f"[{cand.get('symbol')}] spread gate: {spread:.1f} pips > "
                        f"max {max_spread} — skipping execution"
                    )
                    return {
                        "success": False,
                        "skipped": True,
                        "error": (
                            f"Spread {spread:.1f} pips exceeds max {max_spread} "
                            f"for {cand.get('symbol')}"
                        ),
                    }

        # Route through appropriate broker engine
        try:
            qty = cand["sizing"]["lots"] if cand["broker"] == "ctrader" else cand["sizing"]["quantity"]
            if cand["broker"] == "ctrader":
                live_size = self._calculate_size(
                    str(cand.get("symbol") or ""),
                    float(cand.get("entry_price") or 0),
                    float(cand.get("stop_loss") or 0),
                    "ctrader",
                    strategy=cand.get("strategy"),
                )
                cand["sizing"] = live_size
                qty = live_size["lots"]
                hard_max = float(os.getenv("CTRADER_HARD_MAX_LOTS", "1.0") or 10.0)
                if classify_symbol(str(cand.get("symbol") or "")) == "metal":
                    metal_cap = float(self.execution_config.get("max_metal_lots") or 0.01)
                    hard_max = min(hard_max, metal_cap)
                if hard_max > 0:
                    qty = min(float(qty), hard_max)
            side = cand["direction"].upper()
            err_text = ""

            if cand["broker"] == "ctrader":
                if live_ctrader_orders_allowed():
                    connected = await asyncio.to_thread(ctrader_service.ensure_connected)
                    if not connected and ctrader_service.has_credentials():
                        return {
                            "success": False,
                            "error": "cTrader is not connected; refused to simulate a live forex fill.",
                            "candidate_id": candidate_id,
                            "symbol": cand["symbol"],
                        }
                order_res = ctrader_service.place_order(
                    symbol=cand["symbol"],
                    direction=side,
                    quantity=qty,
                    price=cand.get("entry_price"),
                    stop_loss=cand.get("stop_loss"),
                    take_profit=cand.get("take_profit"),
                )
                status = (order_res or {}).get("status", "")
                err_text = str((order_res or {}).get("error") or "")
                success = status in ("ok", "filled", "sent")
                if status == "simulated" and (
                    not live_ctrader_orders_allowed()
                    or not ctrader_service.has_credentials()
                ):
                    success = True
                order_id = order_res.get("order_id") if order_res else None
                msg = f"cTrader order {order_id or 'pending'} placed ({status or 'unknown'})"
                if not success and "MARKET_CLOSED" in err_text.upper():
                    self._note_venue_closed("ctrader", cand_sym)
                    cand["status"] = CandidateStatus.READY
                    cand["execution_result"] = {
                        "success": False,
                        "skipped": True,
                        "order_id": None,
                        "message": err_text,
                        "broker": "ctrader",
                    }
                    return {
                        "success": False,
                        "skipped": True,
                        "candidate_id": candidate_id,
                        "symbol": cand["symbol"],
                        "error": err_text,
                    }
            else:
                order_side = OrderSide.BUY if side == "BUY" else OrderSide.SELL
                fill_price = await self._resolve_mark_price(
                    cand["symbol"], cand["broker"], float(cand.get("entry_price") or 0)
                )
                ut = UnifiedTrading()
                session_id = self._resolve_broker_session(ut, cand["broker"])
                if not session_id:
                    return {
                        "success": False,
                        "candidate_id": candidate_id,
                        "symbol": cand["symbol"],
                        "error": (
                            f"No trading session registered for broker "
                            f"{cand.get('broker')}; refusing to route via the default session."
                        ),
                    }
                order_req = UnifiedOrder(
                    symbol=cand["symbol"],
                    side=order_side,
                    order_type=OrderType.MARKET,
                    quantity=qty,
                    price=fill_price,
                    stop_loss=cand.get("stop_loss"),
                    take_profit=cand.get("take_profit"),
                )
                res = ut.place_order(order_req, session_id=session_id)
                success = res.success
                order_id = res.order_id
                msg = res.message

            cand["execution_result"] = {
                "success": success,
                "order_id": order_id,
                "message": msg,
                "broker": cand["broker"],
            }
            if success:
                cand["status"] = CandidateStatus.EXECUTED
                cand["executed_at"] = datetime.now(timezone.utc).isoformat()
                # Defuse live twins: the position is on, so any remaining
                # same symbol+direction candidate is pure overlapping risk.
                for other_id, other in list(self.candidates.items()):
                    if other_id == candidate_id:
                        continue
                    if (
                        other.get("status") in (CandidateStatus.PENDING, CandidateStatus.READY)
                        and same_crypto_perp_leg(str(other.get("symbol") or ""), cand_sym)
                        and str(other.get("direction") or "").upper() == side
                    ):
                        other["status"] = CandidateStatus.CANCELLED
                        other["cancel_reason"] = f"duplicate of executed {candidate_id}"
                        logger.info(
                            f"[{cand_sym}] Cancelled duplicate candidate {other_id} "
                            f"(superseded by executed {candidate_id})"
                        )
                if cand["broker"] == "ctrader":
                    persist_ctrader_execution(
                        symbol=cand["symbol"],
                        direction=side,
                        quantity=qty,
                        entry_price=float(
                            (order_res or {}).get("price")
                            or (order_res or {}).get("entry_price")
                            or cand.get("entry_price")
                            or 0
                        ),
                        stop_loss=cand.get("stop_loss"),
                        take_profit=cand.get("take_profit"),
                        strategy=cand.get("strategy"),
                        order_id=order_id,
                        position_id=(order_res or {}).get("position_id"),
                        notes=msg,
                    )
            else:
                logger.warning(
                    f"Candidate {candidate_id} execution failed ({cand['broker']}): {msg}"
                )
                reject_detail = f"{err_text} {msg}"
                cool = signal_reject_cooldown_sec()
                if cool > 0 and is_permanent_broker_reject(reject_detail):
                    cand["reject_count"] = int(cand.get("reject_count") or 0) + 1
                    cand["reject_cooldown_until"] = int(time.time()) + cool
                    cand["last_reject_reason"] = (err_text or msg)[:300]
                    logger.warning(
                        f"[{cand_sym}] Candidate {candidate_id} permanent broker reject "
                        f"#{cand['reject_count']}; not retrying for {cool}s: {err_text or msg}"
                    )

            if success:
                # DEVILS_ADVOCATE_LOG_ONLY (demo/paper only): AFTER the order was sent,
                # fire-and-forget one cheap LLM review arguing against it. Never blocks
                # or alters the order; off by default; swallows all errors.
                try:
                    from backend.services import devils_advocate

                    devils_advocate.review_candidate_entry(cand, order_id=order_id, quantity=qty)
                except Exception as _da_err:
                    logger.debug("devils_advocate hook failed: %s", _da_err)

            return {
                "success": success,
                "candidate_id": candidate_id,
                "symbol": cand["symbol"],
                "broker": cand["broker"],
                "order_result": {
                    "success": success,
                    "order_id": order_id,
                    "message": msg,
                },
            }

        except Exception as err:
            logger.error(f"Failed to execute candidate {candidate_id}: {err}")
            return {"success": False, "error": str(err)}


signal_candidate_engine = SignalCandidateEngine()

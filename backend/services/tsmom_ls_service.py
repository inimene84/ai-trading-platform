"""Long/short TSMOM with volatility scaling (TSMOM_LS_VOL) on cTrader demo.

Ported from /workspace/qt-strategy-review-20261231/run_backtests.py
(TSMOM D1 EW long/short: OOS +6.19%, Sharpe 1.03, Max DD -3.8%):
  - Daily (D1) closed bars
  - Lookbacks: [10, 20, 30, 60, 90] days
  - Ensemble signal: mean(sign(close[t] / close[t - L] - 1) for L in lookbacks)
  - Volatility scaling: 20-day realized std * sqrt(365), target_vol=0.10, max_lev=2.0
  - Equal-weight across configured symbols (BTCUSD, ETHUSD)
  - Hard caps:
      * Stop-equivalent risk per position <= TSMOM_LS_MAX_RISK_PCT (0.5% of balance)
      * Total TSMOM notional across all symbols <= TSMOM_LS_MAX_NOTIONAL_MULT (1.0x balance)
      * Protective SL on every order: min(TSMOM_LS_SL_ATR_MULT * ATR14_D1, 6% crypto cap)
      * TP: None (exit on signal flip or protective SL)
  - Rebalance cadence: at most once per closed UTC daily bar (UTC 00:02) plus one
    initial evaluation right after deploy; no intrabar churn.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

STRATEGY_NAME = "TSMOM_LS_VOL"
DEFAULT_LOOKBACKS: Tuple[int, ...] = (10, 20, 30, 60, 90)
DEFAULT_VOL_WIN = 20
DEFAULT_STATE_PATH = "/app/data/tsmom_ls_state.json"


def _truthy(raw: Optional[str], default: bool = False) -> bool:
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)) or default)
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)) or default)
    except (TypeError, ValueError):
        return default


def tsmom_ls_enabled() -> bool:
    return _truthy(os.getenv("TSMOM_LS_ENABLED"), False)


def tsmom_ls_symbols() -> List[str]:
    raw = os.getenv("TSMOM_LS_SYMBOLS", "BTCUSD,ETHUSD") or "BTCUSD,ETHUSD"
    return [s.strip().upper() for s in raw.split(",") if s.strip()]


def _bar_date_utc(bar: Dict[str, Any]) -> str:
    raw = bar.get("date") or bar.get("time") or bar.get("open_time")
    if isinstance(raw, (int, float)):
        ts = float(raw)
        if ts > 1e12:
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
    if isinstance(raw, datetime):
        dt = raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%d")
    s = str(raw or "").strip()
    if len(s) >= 10:
        return s[:10]
    return ""


def closed_daily_bars(
    bars: Sequence[Dict[str, Any]],
    now_utc: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """Return only closed UTC daily bars (drops today's still-forming UTC bar)."""
    if not bars:
        return []
    today_str = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%d")
    out = list(bars)
    if out and _bar_date_utc(out[-1]) >= today_str:
        out = out[:-1]
    return out


def compute_tsmom_signal(
    bars: Sequence[Dict[str, Any]],
    *,
    lookbacks: Sequence[int] = DEFAULT_LOOKBACKS,
    vol_win: int = DEFAULT_VOL_WIN,
    target_vol: float = 0.10,
    max_lev: float = 2.0,
    sl_atr_mult: float = 2.0,
    max_stop_pct: float = 0.06,
    now_utc: Optional[datetime] = None,
) -> Optional[Dict[str, Any]]:
    """Pure, side-effect-free TSMOM D1 signal & protective stop computation."""
    closed = closed_daily_bars(bars, now_utc=now_utc)
    min_needed = max(max(lookbacks) + 1, vol_win + 2, 16)
    if len(closed) < min_needed:
        return None

    closes = [float(b["close"]) for b in closed]
    highs = [float(b["high"]) for b in closed]
    lows = [float(b["low"]) for b in closed]
    last_close = closes[-1]
    if last_close <= 0:
        return None

    lookback_signs: Dict[int, float] = {}
    sig_sum = 0.0
    for lb in lookbacks:
        prev = closes[-1 - lb]
        if prev <= 0:
            s_l = 0.0
        else:
            mom = (last_close / prev) - 1.0
            s_l = 1.0 if mom > 0 else (-1.0 if mom < 0 else 0.0)
        lookback_signs[int(lb)] = s_l
        sig_sum += s_l
    sig = sig_sum / float(len(lookbacks))

    rets = [
        (closes[i] / closes[i - 1]) - 1.0
        for i in range(len(closes) - vol_win, len(closes))
        if closes[i - 1] > 0
    ]
    if len(rets) < 2:
        return None
    mean_r = sum(rets) / len(rets)
    var_r = sum((r - mean_r) ** 2 for r in rets) / (len(rets) - 1)
    ann_vol = math.sqrt(max(var_r, 0.0)) * math.sqrt(365.0)
    if ann_vol < 1e-6:
        raw_weight = 0.0
    else:
        raw_weight = sig * (target_vol / ann_vol)
        raw_weight = max(-max_lev, min(max_lev, raw_weight))

    trs: List[float] = []
    for i in range(len(closed) - 14, len(closed)):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        trs.append(tr)
    atr14 = sum(trs) / len(trs) if trs else 0.0
    if atr14 <= 0:
        return None

    stop_dist = min(sl_atr_mult * atr14, max_stop_pct * last_close)
    stop_dist = max(stop_dist, 0.005 * last_close)

    if sig > 0 and raw_weight > 0.01:
        direction = "BUY"
        stop_loss = round(last_close - stop_dist, 5)
    elif sig < 0 and raw_weight < -0.01:
        direction = "SELL"
        stop_loss = round(last_close + stop_dist, 5)
    else:
        direction = "FLAT"
        stop_loss = None

    return {
        "strategy": STRATEGY_NAME,
        "bar_date": _bar_date_utc(closed[-1]),
        "close": last_close,
        "signal": round(sig, 4),
        "direction": direction,
        "ann_vol": round(ann_vol, 4),
        "raw_weight": round(raw_weight, 4),
        "atr14": round(atr14, 5),
        "stop_distance": round(stop_dist, 5),
        "stop_pct": round(stop_dist / last_close, 4),
        "stop_loss": stop_loss,
        "take_profit": None,
        "lookback_signs": lookback_signs,
    }


def compute_tsmom_size(
    *,
    symbol: str,
    entry_price: float,
    stop_loss: float,
    raw_weight: float,
    equity: float,
    num_symbols: int,
    existing_tsmom_notional: float,
    units_per_lot: float,
    min_lots: float,
    step_lots: float,
    max_lots: float,
    quote_to_usd: float = 1.0,
    max_risk_pct: float = 0.5,
    max_notional_mult: float = 1.0,
) -> Dict[str, Any]:
    """Compute vol-scaled lots strictly within risk (<=0.5%) and total notional (<=1x) caps."""
    stop_dist = abs(float(entry_price) - float(stop_loss))
    units = max(float(units_per_lot), 1e-9)
    rate = float(quote_to_usd) if quote_to_usd > 0 else 1.0
    n_syms = max(int(num_symbols), 1)
    eq = max(float(equity), 0.0)

    if eq <= 0 or entry_price <= 0 or stop_dist <= 0 or abs(raw_weight) <= 1e-6:
        return {
            "lots": 0.0,
            "notional_usd": 0.0,
            "risk_usd": 0.0,
            "risk_pct": 0.0,
            "skip_reason": "invalid equity, price, stop, or zero weight",
        }

    vol_notional = abs(raw_weight) * (eq / n_syms)
    notional_headroom = max(0.0, (max_notional_mult * eq) - max(0.0, existing_tsmom_notional))
    target_notional = min(vol_notional, notional_headroom)
    notional_per_lot = entry_price * units * rate
    vol_notional_lots = target_notional / max(notional_per_lot, 1e-9)

    max_risk_usd = eq * (max_risk_pct / 100.0)
    risk_per_lot = stop_dist * units * rate
    risk_cap_lots = max_risk_usd / max(risk_per_lot, 1e-9)

    raw_lots = min(vol_notional_lots, risk_cap_lots)
    if max_lots > 0:
        raw_lots = min(raw_lots, max_lots)

    if step_lots > 0:
        lots = round(math.floor((raw_lots + 1e-12) / step_lots) * step_lots, 8)
    else:
        lots = round(raw_lots, 8)

    if lots < min_lots:
        min_risk_usd = min_lots * risk_per_lot
        min_notional_usd = min_lots * notional_per_lot
        if min_risk_usd <= max_risk_usd + 1e-9 and min_notional_usd <= notional_headroom + 1e-9:
            lots = min_lots
        else:
            reasons = []
            if min_risk_usd > max_risk_usd:
                reasons.append(
                    "min_lots=%s risk=$%.2f (%.2f%%) > cap $%.2f (%.2f%%)"
                    % (min_lots, min_risk_usd, (min_risk_usd / eq) * 100.0, max_risk_usd, max_risk_pct)
                )
            if min_notional_usd > notional_headroom:
                reasons.append(
                    "min_lots=%s notional=$%.2f > headroom $%.2f"
                    % (min_lots, min_notional_usd, notional_headroom)
                )
            return {
                "lots": 0.0,
                "notional_usd": round(min_notional_usd, 2),
                "risk_usd": round(min_risk_usd, 2),
                "risk_pct": round((min_risk_usd / eq) * 100.0, 3),
                "skip_reason": "; ".join(reasons) or ("below min_lots=%s" % min_lots),
            }

    notional_usd = round(lots * notional_per_lot, 2)
    risk_usd = round(lots * risk_per_lot, 2)
    risk_pct = round((risk_usd / eq) * 100.0, 3)
    return {
        "lots": lots,
        "notional_usd": notional_usd,
        "risk_usd": risk_usd,
        "risk_pct": risk_pct,
        "skip_reason": None,
    }


def _to_binance_symbol(symbol: str) -> str:
    s = str(symbol or "").upper().replace("/", "").replace("-", "")
    if s.endswith("USD") and not s.endswith("USDT") and not s.endswith("USDC"):
        return s + "T"
    return s


def _canon_key(symbol: str) -> str:
    s = str(symbol or "").upper().replace("/", "").replace("-", "")
    for suffix in ("USDT", "USDC", "USD"):
        if s.endswith(suffix) and len(s) > len(suffix):
            return s[:-len(suffix)] + "USD"
    return s


class TSMOMLSService:
    """Supervised daily rebalance service for TSMOM_LS_VOL on cTrader demo."""

    def __init__(self, state_path: Optional[str] = None) -> None:
        self.state_path = Path(state_path or os.getenv("TSMOM_LS_STATE_PATH", DEFAULT_STATE_PATH))
        self._state: Dict[str, Any] = self._load_state()

    def _load_state(self) -> Dict[str, Any]:
        try:
            if self.state_path.exists():
                return json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception as err:
            logger.warning("TSMOM_LS_VOL state load skipped: %s", err)
        return {}

    def _save_state(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps(self._state, indent=2), encoding="utf-8")
        except Exception as err:
            logger.warning("TSMOM_LS_VOL state save failed: %s", err)

    async def fetch_daily_bars(self, symbol: str, count: int = 120) -> List[Dict[str, Any]]:
        """Fetch D1 bars from Binance (primary for crypto) with cTrader fallback."""
        try:
            from backend.services.binance_market_data import binance_market_data
            bsym = _to_binance_symbol(symbol)
            bars = await binance_market_data.get_klines(bsym, interval="1d", limit=count)
            if bars and len(bars) >= 95:
                return bars
        except Exception as err:
            logger.debug("TSMOM_LS_VOL Binance D1 fetch failed for %s: %s", symbol, err)

        try:
            from backend.services.ctrader_service import ctrader_service
            bars = await asyncio.to_thread(ctrader_service.get_trendbars, symbol, "D1", count=count)
            if bars:
                return bars
        except Exception as err:
            logger.warning("TSMOM_LS_VOL cTrader D1 fallback failed for %s: %s", symbol, err)
        return []

    def _resolve_equity(self) -> float:
        from backend.services.ctrader_service import ctrader_service
        try:
            info = ctrader_service.get_account_info() or {}
            bal = float(info.get("balance") or info.get("equity") or 0.0)
            if bal > 0:
                return bal
        except Exception:
            pass
        return float(os.getenv("CTRADER_FALLBACK_EQUITY", "830.0") or 830.0)

    def _resolve_entry_price(self, symbol: str, fallback: float) -> float:
        from backend.services.ctrader_service import ctrader_service
        try:
            norm = ctrader_service._normalize_symbol(symbol)
            spot = (getattr(ctrader_service, "_last_spots", None) or {}).get(norm)
            if spot:
                bid = float(spot.get("bid") or 0.0)
                ask = float(spot.get("ask") or 0.0)
                if bid > 0 and ask > 0:
                    return (bid + ask) / 2.0
                if bid > 0:
                    return bid
                if ask > 0:
                    return ask
        except Exception:
            pass
        return fallback

    def _symbol_sizing_params(self, symbol: str, entry_price: float) -> Dict[str, float]:
        from backend.services.ctrader_service import ctrader_service
        spec = ctrader_service.get_symbol_specification(symbol) or {}
        lot_cents = float(ctrader_service.lot_size_cents(symbol) or 100.0)
        min_vol = float(ctrader_service.min_volume_cents(symbol) or 1.0)
        step_vol = float(ctrader_service.step_volume_cents(symbol) or 1.0)
        min_lots = (min_vol / lot_cents) if lot_cents else 0.01
        step_lots = (step_vol / lot_cents) if lot_cents else min_lots
        units_fn = getattr(ctrader_service, "units_per_lot", None)
        units = float(units_fn(symbol)) if callable(units_fn) else float(spec.get("lot_size") or 1.0)
        rate_fn = getattr(ctrader_service, "quote_to_usd_rate", None)
        raw_rate = rate_fn(symbol, entry_price) if callable(rate_fn) else 1.0
        rate = float(raw_rate) if isinstance(raw_rate, (int, float)) and not isinstance(raw_rate, bool) and raw_rate > 0 else 1.0
        max_lots = _env_float("CTRADER_MAX_LOTS", 0.20)
        return {
            "units_per_lot": units,
            "min_lots": min_lots,
            "step_lots": step_lots,
            "max_lots": max_lots,
            "quote_to_usd": rate,
        }

    def _open_tsmom_db_positions(self) -> Dict[str, Any]:
        """Map canonical symbol -> open Trade row for TSMOM_LS_VOL on cTrader."""
        out: Dict[str, Any] = {}
        try:
            from backend.database.connection import SessionLocal
            from backend.database.models import Trade
            db = SessionLocal()
            try:
                rows = (
                    db.query(Trade)
                    .filter(
                        Trade.strategy == STRATEGY_NAME,
                        Trade.status == "open",
                        Trade.broker == "ctrader",
                    )
                    .order_by(Trade.timestamp.desc())
                    .all()
                )
                for r in rows:
                    k = _canon_key(r.symbol)
                    if k not in out:
                        out[k] = {
                            "id": r.id,
                            "symbol": r.symbol,
                            "direction": str(r.direction or "").upper(),
                            "quantity": float(r.quantity or 0.0),
                            "entry_price": float(r.entry_price or 0.0),
                            "broker_position_id": r.broker_position_id,
                        }
            finally:
                db.close()
        except Exception as err:
            logger.debug("TSMOM_LS_VOL DB open lookup failed: %s", err)
        return out

    async def evaluate_once(
        self,
        *,
        dry_run: bool = False,
        force_rebalance: bool = False,
        equity_override: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """Evaluate all configured symbols and (unless dry_run) execute rebalances."""
        symbols = tsmom_ls_symbols()
        target_vol = _env_float("TSMOM_LS_TARGET_VOL", 0.10)
        max_lev = _env_float("TSMOM_LS_MAX_LEV", 2.0)
        max_risk_pct = _env_float("TSMOM_LS_MAX_RISK_PCT", 0.5)
        max_notional_mult = _env_float("TSMOM_LS_MAX_NOTIONAL_MULT", 1.0)
        sl_atr_mult = _env_float("TSMOM_LS_SL_ATR_MULT", 2.0)
        max_stop_pct = _env_float("CTRADER_MAX_CRYPTO_STOP_PCT", 0.06)

        results: List[Dict[str, Any]] = []
        if not dry_run:
            from backend.services.sentry_state import is_trading_allowed
            if not is_trading_allowed():
                logger.warning("TSMOM_LS_VOL skipped: trading halted by Sentry")
                return results

        equity = float(equity_override) if equity_override is not None else self._resolve_equity()

        live_by_canon: Dict[str, List[Dict[str, Any]]] = {}
        if not dry_run:
            from backend.services.ctrader_service import ctrader_service
            from backend.services.trading_mode import live_ctrader_orders_allowed
            if live_ctrader_orders_allowed():
                connected = await asyncio.to_thread(ctrader_service.ensure_connected)
                if not connected and ctrader_service.has_credentials():
                    logger.warning("TSMOM_LS_VOL skipped: cTrader not connected")
                    return results
            for pos in ctrader_service.get_positions() or []:
                ck = _canon_key(pos.get("symbol", ""))
                live_by_canon.setdefault(ck, []).append(pos)

        tsmom_db = {} if dry_run else self._open_tsmom_db_positions()

        existing_tsmom_notional = 0.0
        for ck, db_row in tsmom_db.items():
            for lp in live_by_canon.get(ck, []):
                if not db_row.get("broker_position_id") or str(lp.get("position_id")) == str(db_row.get("broker_position_id")):
                    qty = float(lp.get("quantity") or db_row.get("quantity") or 0.0)
                    px = float(lp.get("entry_price") or db_row.get("entry_price") or 0.0)
                    existing_tsmom_notional += abs(qty * px)

        shadow_reason: Optional[str] = None
        if not dry_run:
            from backend.services.strategy_mandate import evaluate_strategy_mandate
            from backend.services.kelly_pause import evaluate_kelly_pause
            m_stat = evaluate_strategy_mandate(STRATEGY_NAME, broker="ctrader")
            if m_stat.revoked:
                shadow_reason = "mandate revoked: " + m_stat.reason
            else:
                k_stat = evaluate_kelly_pause(STRATEGY_NAME, broker="ctrader")
                if k_stat.paused:
                    shadow_reason = "kelly paused: " + k_stat.reason

        for sym in symbols:
            ck = _canon_key(sym)
            bars = await self.fetch_daily_bars(sym, count=120)
            sig = compute_tsmom_signal(
                bars,
                target_vol=target_vol,
                max_lev=max_lev,
                sl_atr_mult=sl_atr_mult,
                max_stop_pct=max_stop_pct,
            )
            if sig is None:
                logger.warning("[%s] TSMOM_LS_VOL: insufficient D1 bars (%d)", sym, len(bars))
                results.append({"symbol": sym, "action": "skip", "reason": "insufficient_bars"})
                continue

            bar_date = sig["bar_date"]
            last_dates = self._state.get("last_bar_date") or {}
            if not dry_run and not force_rebalance and last_dates.get(ck) == bar_date:
                logger.debug("[%s] TSMOM_LS_VOL already evaluated for D1 bar %s", sym, bar_date)
                results.append({"symbol": sym, "action": "already_evaluated", "bar_date": bar_date})
                continue

            entry_price = sig["close"] if dry_run else self._resolve_entry_price(sym, sig["close"])
            direction = sig["direction"]
            stop_loss = sig["stop_loss"]
            if direction in ("BUY", "SELL") and stop_loss is not None:
                from backend.services.ctrader_service import CTraderService
                sd = sig["stop_distance"]
                raw_sl = round(entry_price - sd, 5) if direction == "BUY" else round(entry_price + sd, 5)
                clamped_sl, _ = CTraderService.clamp_protective_prices(
                    sym, entry_price, raw_sl, None, direction=direction
                )
                stop_loss = clamped_sl if clamped_sl is not None else raw_sl

            params = self._symbol_sizing_params(sym, entry_price)
            sizing = (
                compute_tsmom_size(
                    symbol=sym,
                    entry_price=entry_price,
                    stop_loss=stop_loss,
                    raw_weight=sig["raw_weight"],
                    equity=equity,
                    num_symbols=len(symbols),
                    existing_tsmom_notional=existing_tsmom_notional,
                    max_risk_pct=max_risk_pct,
                    max_notional_mult=max_notional_mult,
                    **params,
                )
                if direction in ("BUY", "SELL") and stop_loss is not None
                else {"lots": 0.0, "notional_usd": 0.0, "risk_usd": 0.0, "risk_pct": 0.0, "skip_reason": "FLAT"}
            )

            item: Dict[str, Any] = {
                "symbol": sym,
                "bar_date": bar_date,
                "direction": direction,
                "signal": sig["signal"],
                "ann_vol": sig["ann_vol"],
                "raw_weight": sig["raw_weight"],
                "entry_price": round(entry_price, 5),
                "stop_loss": stop_loss,
                "atr14": sig["atr14"],
                "equity": round(equity, 2),
                "sizing": sizing,
                "lookback_signs": sig["lookback_signs"],
            }

            if dry_run:
                item["action"] = "dry_run"
                results.append(item)
                continue

            last_dates[ck] = bar_date
            self._state["last_bar_date"] = last_dates
            self._save_state()

            live_pos_list = live_by_canon.get(ck, [])
            own_db = tsmom_db.get(ck)
            own_live = None
            if own_db and live_pos_list:
                for lp in live_pos_list:
                    if not own_db.get("broker_position_id") or str(lp.get("position_id")) == str(own_db.get("broker_position_id")):
                        own_live = lp
                        break

            if own_live is not None:
                cur_side = str(own_live.get("direction") or own_live.get("side") or own_db.get("direction") or "").upper()
                if cur_side == direction:
                    logger.info(
                        "[%s] TSMOM_LS_VOL hold existing %s (bar=%s, sig=%.2f, w=%.3f)",
                        sym, cur_side, bar_date, sig["signal"], sig["raw_weight"],
                    )
                    item["action"] = "hold"
                    results.append(item)
                    continue
                from backend.services.ctrader_service import ctrader_service
                pid = own_live.get("position_id")
                vol = float(own_live.get("quantity") or own_db.get("quantity") or 0.0)
                close_res = await asyncio.to_thread(
                    ctrader_service.close_position, pid, symbol=sym, volume=vol
                )
                logger.info(
                    "[%s] TSMOM_LS_VOL closed %s pos=%s on signal flip -> %s (%s)",
                    sym, cur_side, pid, direction, close_res,
                )
                existing_tsmom_notional = max(0.0, existing_tsmom_notional - abs(vol * entry_price))
                live_pos_list = [p for p in live_pos_list if str(p.get("position_id")) != str(pid)]

            if direction == "FLAT":
                item["action"] = "flat"
                results.append(item)
                continue

            if live_pos_list and _truthy(os.getenv("CTRADER_ONE_POSITION_PER_SYMBOL"), True):
                from backend.services.ctrader_service import ctrader_service as _ct_svc
                _is_hedging = bool(getattr(_ct_svc, "is_hedging_account", lambda: False)())
                if _is_hedging:
                    _blocking = [
                        p for p in live_pos_list
                        if str(p.get("side") or p.get("direction") or "").upper() == direction.upper()
                    ]
                else:
                    _blocking = live_pos_list
                if _blocking:
                    logger.info(
                        "[%s] TSMOM_LS_VOL skip %s: cTrader %s position is already open on %s (duplicate guard; hedging=%s)",
                        sym, direction, direction if _is_hedging else "any", ck, _is_hedging,
                    )
                    item["action"] = "skip_duplicate"
                    results.append(item)
                    continue
                logger.info(
                    "[%s] TSMOM_LS_VOL allowing opposite-direction %s on hedged cTrader account (%s has opposite open pos)",
                    sym, direction, ck,
                )

            if shadow_reason:
                logger.info(
                    "[%s] TSMOM_LS_VOL shadow-only %s (bar=%s, sig=%.2f, lots=%.4f): %s",
                    sym, direction, bar_date, sig["signal"], sizing["lots"], shadow_reason,
                )
                item["action"] = "shadow"
                item["reason"] = shadow_reason
                results.append(item)
                continue

            if sizing.get("skip_reason") or float(sizing.get("lots") or 0.0) <= 0:
                logger.info(
                    "[%s] TSMOM_LS_VOL skip %s (bar=%s, sig=%.2f, w=%.3f): %s",
                    sym, direction, bar_date, sig["signal"], sig["raw_weight"], sizing.get("skip_reason"),
                )
                item["action"] = "skip_size"
                item["reason"] = sizing.get("skip_reason")
                results.append(item)
                continue

            from backend.services.ctrader_service import ctrader_service
            from backend.services.ctrader_trade_sync import persist_ctrader_execution
            from backend.services.trading_mode import live_ctrader_orders_allowed

            lots = float(sizing["lots"])
            order_res = await asyncio.to_thread(
                ctrader_service.place_order,
                symbol=sym,
                direction=direction,
                quantity=lots,
                price=entry_price,
                stop_loss=stop_loss,
                take_profit=None,
            )
            status = str((order_res or {}).get("status") or "")
            success = status in ("ok", "filled", "sent") or (
                status == "simulated"
                and (not live_ctrader_orders_allowed() or not ctrader_service.has_credentials())
            )
            order_id = (order_res or {}).get("order_id")
            pos_id = (order_res or {}).get("position_id")
            msg = (
                "TSMOM_LS_VOL %s bar=%s sig=%+.2f vol=%.2f w=%+.3f (%s)"
                % (direction, bar_date, sig["signal"], sig["ann_vol"], sig["raw_weight"], status or "unknown")
            )
            if success:
                existing_tsmom_notional += float(sizing["notional_usd"])
                persist_ctrader_execution(
                    symbol=sym,
                    direction=direction,
                    quantity=lots,
                    entry_price=float(
                        (order_res or {}).get("price")
                        or (order_res or {}).get("entry_price")
                        or entry_price
                    ),
                    stop_loss=stop_loss,
                    take_profit=None,
                    strategy=STRATEGY_NAME,
                    order_id=order_id,
                    position_id=pos_id,
                    notes=msg,
                )
                logger.info(
                    "[%s] TSMOM_LS_VOL EXECUTED %s lots=%.4f entry=%.2f sl=%.2f risk=$%.2f (%.2f%%) order=%s",
                    sym, direction, lots, entry_price, stop_loss,
                    sizing["risk_usd"], sizing["risk_pct"], order_id,
                )
                item["action"] = "executed"
                item["order_id"] = order_id
                item["position_id"] = pos_id
            else:
                logger.warning("[%s] TSMOM_LS_VOL order failed (%s): %s", sym, status, order_res)
                item["action"] = "failed"
                item["error"] = str((order_res or {}).get("error") or status)
            results.append(item)

        return results

    @staticmethod
    def _seconds_until_next_rebalance(now_utc: Optional[datetime] = None) -> float:
        now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        hr = _env_int("TSMOM_LS_REBAL_HOUR_UTC", 0)
        mn = _env_int("TSMOM_LS_REBAL_MINUTE_UTC", 2)
        nxt = now.replace(hour=hr, minute=mn, second=0, microsecond=0)
        if nxt <= now:
            nxt += timedelta(days=1)
        return max(60.0, (nxt - now).total_seconds())

    async def run_loop(self) -> None:
        """Initial evaluation after deploy startup, then once daily after UTC 00:00 close."""
        logger.info(
            "TSMOM_LS_VOL service initialized (symbols=%s, target_vol=%.2f, max_risk=%.2f%%, max_notional=%.2fx)",
            ",".join(tsmom_ls_symbols()),
            _env_float("TSMOM_LS_TARGET_VOL", 0.10),
            _env_float("TSMOM_LS_MAX_RISK_PCT", 0.5),
            _env_float("TSMOM_LS_MAX_NOTIONAL_MULT", 1.0),
        )
        await asyncio.sleep(15.0)
        try:
            await self.evaluate_once(dry_run=False, force_rebalance=False)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            logger.error("TSMOM_LS_VOL initial evaluation error: %s", err, exc_info=True)

        while True:
            wait_s = self._seconds_until_next_rebalance()
            logger.info("TSMOM_LS_VOL next daily evaluation in %.0fs", wait_s)
            await asyncio.sleep(wait_s)
            try:
                await self.evaluate_once(dry_run=False, force_rebalance=False)
            except asyncio.CancelledError:
                raise
            except Exception as err:
                logger.error("TSMOM_LS_VOL daily evaluation error: %s", err, exc_info=True)


tsmom_ls_service = TSMOMLSService()

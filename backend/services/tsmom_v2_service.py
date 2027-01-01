"""Supervised Binance PAPER trading service for TSMOM v2 (V16 & V17).

Paper-only hard guard: refuses to operate unless BINANCE_DRY_RUN=true.
Runs daily at UTC bar close (default 00:02 UTC) plus an initial evaluation on startup.
Positions change ONLY through daily rebalancing or the per-position -8% emergency stop.
Existing exit manager, partial TP, trailing stop, duplicate guard, opposite-direction
flatten, HTF gate, and 30-trade Kelly pause are explicitly bypassed for TSMOM_V2_*.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import httpx
import pandas as pd

from backend.services.tsmom_v2_engine import (
    DEFAULT_MIN_NOTIONALS,
    TSMOM_V2_BASE_ASSETS,
    VARIANT_SPECS,
    SmoothRiskState,
    VariantSpec,
    compute_smooth_risk_multiplier,
    compute_variant_weights,
)

logger = logging.getLogger(__name__)

DEFAULT_STATE_PATH = "/app/data/tsmom_v2_state.json"
TSMOM_V2_STRATEGY_PREFIX = "TSMOM_V2_"
BINANCE_FUTURES_KLINES_URL = "https://fapi.binance.com/fapi/v1/klines"
BINANCE_SPOT_KLINES_URL = "https://api.binance.com/api/v3/klines"
BINANCE_FUTURES_TICKER_URL = "https://fapi.binance.com/fapi/v1/ticker/price"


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


def tsmom_v2_paper_enabled() -> bool:
    return _truthy(os.getenv("TSMOM_V2_PAPER_ENABLED"), False)


def tsmom_v2_smooth_risk_enabled() -> bool:
    return _truthy(os.getenv("TSMOM_V2_SMOOTH_RISK"), True)


def tsmom_v2_sleeve_usd() -> float:
    return max(100.0, _env_float("TSMOM_V2_SLEEVE_USD", 10000.0))


def tsmom_v2_emergency_stop_pct() -> float:
    val = _env_float("TSMOM_V2_EMERGENCY_STOP_PCT", 0.08)
    return max(0.01, min(0.50, val))


def tsmom_v2_variants() -> List[str]:
    raw = os.getenv("TSMOM_V2_VARIANTS", "V16,V17") or "V16,V17"
    out = []
    for tok in raw.split(","):
        v = tok.strip().upper()
        if v in VARIANT_SPECS and v not in out:
            out.append(v)
    return out


def binance_dry_run_active() -> bool:
    return _truthy(os.getenv("BINANCE_DRY_RUN"), False)


def is_tsmom_v2_strategy(strategy: Optional[str]) -> bool:
    return str(strategy or "").strip().upper().startswith(TSMOM_V2_STRATEGY_PREFIX)


def resolve_execution_symbols() -> Dict[str, str]:
    """Map base asset -> Binance USDC perp symbol (with USDT fallback if USDC is unlisted)."""
    listing_fn = None
    try:
        from backend.services.binance_futures_service import binance_futures_broker

        listing_fn = getattr(binance_futures_broker, "futures_listing_status", None)
    except Exception:
        listing_fn = None

    resolved: Dict[str, str] = {}
    for base in TSMOM_V2_BASE_ASSETS:
        usdc = f"{base}USDC"
        usdt = f"{base}USDT"
        if listing_fn is not None:
            try:
                if listing_fn(usdc) is False:
                    resolved[base] = usdt
                    continue
            except Exception:
                pass
        resolved[base] = usdc
    return resolved


async def fetch_closed_daily_bars(
    symbol: str,
    limit: int = 220,
    client: Optional[httpx.AsyncClient] = None,
) -> pd.DataFrame:
    """Fetch strictly closed UTC 1D OHLCV bars from Binance public API.

    Uses futures klines first (preferring USDC then USDT for deep history),
    falling back to spot klines. Drops any still-forming daily bar (close_time > now).
    """
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    base = symbol.upper().replace("USDC", "").replace("USDT", "")
    candidates = [
        (BINANCE_FUTURES_KLINES_URL, f"{base}USDC"),
        (BINANCE_FUTURES_KLINES_URL, f"{base}USDT"),
        (BINANCE_SPOT_KLINES_URL, f"{base}USDT"),
    ]

    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(timeout=20.0)
    try:
        for url, pair in candidates:
            try:
                resp = await client.get(url, params={"symbol": pair, "interval": "1d", "limit": limit})
                if resp.status_code != 200:
                    continue
                raw = resp.json()
                if not isinstance(raw, list) or len(raw) < 110:
                    continue
                rows = []
                for k in raw:
                    open_ms = int(k[0])
                    close_ms = int(k[6])
                    if close_ms > now_ms:
                        continue
                    dt_str = datetime.fromtimestamp(open_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
                    rows.append(
                        {
                            "date": dt_str,
                            "open": float(k[1]),
                            "high": float(k[2]),
                            "low": float(k[3]),
                            "close": float(k[4]),
                            "volume": float(k[5]),
                        }
                    )
                if len(rows) >= 110:
                    df = pd.DataFrame(rows).drop_duplicates("date").sort_values("date").set_index("date")
                    return df
            except Exception as exc:
                logger.debug("TSMOM_V2 klines fetch failed (%s %s): %s", url, pair, exc)
                continue
    finally:
        if own_client:
            await client.aclose()
    return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])


async def fetch_latest_prices(
    symbols: Sequence[str],
    client: Optional[httpx.AsyncClient] = None,
) -> Dict[str, float]:
    """Fetch latest mark/last prices from Binance public futures ticker endpoint."""
    out: Dict[str, float] = {}
    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(timeout=15.0)
    try:
        resp = await client.get(BINANCE_FUTURES_TICKER_URL)
        if resp.status_code == 200:
            data = resp.json()
            price_map = {str(item.get("symbol", "")).upper(): float(item.get("price", 0.0)) for item in data}
            for sym in symbols:
                s_u = sym.upper()
                if s_u in price_map and price_map[s_u] > 0:
                    out[s_u] = price_map[s_u]
                else:
                    alt = s_u.replace("USDC", "USDT")
                    if alt in price_map and price_map[alt] > 0:
                        out[s_u] = price_map[alt]
    except Exception as exc:
        logger.warning("TSMOM_V2 ticker price fetch failed: %s", exc)
    finally:
        if own_client:
            await client.aclose()
    return out


class TSMOMV2Service:
    """Supervised daily paper rebalance service for TSMOM_V2_V16 and TSMOM_V2_V17."""

    def __init__(self, state_path: Optional[str] = None):
        self.state_path = Path(state_path or os.getenv("TSMOM_V2_STATE_PATH", DEFAULT_STATE_PATH))
        self._state: Dict[str, Any] = self._load_state()

    def _load_state(self) -> Dict[str, Any]:
        try:
            if self.state_path.exists():
                return json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception as err:
            logger.warning("TSMOM_V2 state load skipped: %s", err)
        return {"variants": {}}

    def _save_state(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._state, indent=2, sort_keys=True), encoding="utf-8")
            tmp.replace(self.state_path)
        except Exception as err:
            logger.warning("TSMOM_V2 state save failed: %s", err)

    def _ensure_variant_state(self, variant: str) -> Dict[str, Any]:
        variants = self._state.setdefault("variants", {})
        sleeve = tsmom_v2_sleeve_usd()
        if variant not in variants:
            variants[variant] = {
                "strategy": VARIANT_SPECS[variant].strategy_name,
                "last_bar_date": None,
                "last_rebalance_utc": None,
                "sleeve_initial_usd": sleeve,
                "sleeve_equity_usd": sleeve,
                "sleeve_peak_equity_usd": sleeve,
                "realized_pnl_usd": 0.0,
                "unrealized_pnl_usd": 0.0,
                "smooth_risk_mult": 1.0,
                "smooth_risk": {},
                "trade_r_history": [],
                "exec_weights": {},
                "target_weights": {},
                "positions": {},
            }
        return variants[variant]

    def _get_open_trades(self, db, strategy_name: str) -> Dict[str, Any]:
        from backend.database.models import Trade

        rows = (
            db.query(Trade)
            .filter(
                Trade.strategy == strategy_name,
                Trade.status.in_(["open", "filled"]),
            )
            .order_by(Trade.id.asc())
            .all()
        )
        return {str(r.symbol).upper(): r for r in rows}

    def _close_paper_trade(
        self,
        db,
        trade,
        exit_price: float,
        reason: str,
        vstate: Dict[str, Any],
    ) -> float:
        qty = float(trade.quantity or 0.0)
        entry = float(trade.entry_price or 0.0)
        if trade.direction == "BUY":
            pnl = (exit_price - entry) * qty
        else:
            pnl = (entry - exit_price) * qty

        trade.exit_price = float(exit_price)
        trade.pnl = round(float(pnl), 6)
        trade.status = "closed"
        trade.closed_at = datetime.now(timezone.utc)
        trade.notes = f"{trade.notes or ''} | {reason}".strip(" |")

        vstate["realized_pnl_usd"] = round(float(vstate.get("realized_pnl_usd", 0.0)) + pnl, 6)
        notional = abs(entry * qty)
        risk_usd = max(notional * tsmom_v2_emergency_stop_pct(), 1e-6)
        r_mult = pnl / risk_usd
        hist = list(vstate.get("trade_r_history") or [])
        hist.append(round(float(r_mult), 6))
        vstate["trade_r_history"] = hist[-120:]

        try:
            from backend.services.binance_futures_service import binance_futures_broker

            if getattr(binance_futures_broker, "dry_run", False):
                close_dir = "SELL" if trade.direction == "BUY" else "BUY"
                binance_futures_broker.place_order(
                    symbol=trade.symbol,
                    direction=close_dir,
                    action="close",
                    quantity=qty,
                    price=exit_price,
                    comment=f"{trade.strategy}:{reason}",
                )
        except Exception:
            pass

        return pnl

    def _open_paper_trade(
        self,
        db,
        strategy_name: str,
        symbol: str,
        direction: str,
        quantity: float,
        entry_price: float,
        notes: str,
    ):
        from backend.database.models import Trade

        stop_pct = tsmom_v2_emergency_stop_pct()
        sl = round(entry_price * (1.0 - stop_pct), 6) if direction == "BUY" else round(entry_price * (1.0 + stop_pct), 6)
        trade = Trade(
            symbol=symbol,
            direction=direction,
            quantity=round(float(quantity), 8),
            entry_price=float(entry_price),
            filled_price=float(entry_price),
            stop_loss=sl,
            take_profit=None,
            status="open",
            strategy=strategy_name,
            broker="binance_futures",
            exchange="binance_futures",
            mode="paper",
            notes=notes,
        )
        db.add(trade)

        try:
            from backend.services.binance_futures_service import binance_futures_broker

            if getattr(binance_futures_broker, "dry_run", False):
                binance_futures_broker.place_order(
                    symbol=symbol,
                    direction=direction,
                    action="open",
                    quantity=quantity,
                    price=entry_price,
                    stop_loss=sl,
                    comment=f"{strategy_name}:rebalance",
                )
        except Exception:
            pass

        return trade

    async def check_emergency_stops(self) -> Dict[str, Any]:
        """Enforce per-position -8% emergency stop on open TSMOM_V2 paper trades."""
        if not tsmom_v2_paper_enabled():
            return {"status": "disabled"}
        if not binance_dry_run_active():
            return {"status": "blocked_not_dry_run"}

        from backend.database.connection import SessionLocal

        stop_pct = tsmom_v2_emergency_stop_pct()
        closed_events: List[Dict[str, Any]] = []
        db = SessionLocal()
        try:
            open_by_var: Dict[str, Dict[str, Any]] = {}
            all_syms: set = set()
            for variant in tsmom_v2_variants():
                spec = VARIANT_SPECS[variant]
                om = self._get_open_trades(db, spec.strategy_name)
                open_by_var[variant] = om
                all_syms.update(om.keys())

            if not all_syms:
                return {"status": "ok", "checked": 0, "stopped": 0}

            prices = await fetch_latest_prices(sorted(all_syms))
            for variant, open_map in open_by_var.items():
                vstate = self._ensure_variant_state(variant)
                for sym, trade in open_map.items():
                    px = prices.get(sym)
                    entry = float(trade.entry_price or 0.0)
                    if not px or entry <= 0:
                        continue
                    ret = (px - entry) / entry if trade.direction == "BUY" else (entry - px) / entry
                    if ret <= -stop_pct:
                        pnl = self._close_paper_trade(
                            db,
                            trade,
                            px,
                            f"TSMOM_V2 emergency_stop ({ret * 100:.2f}% <= -{stop_pct * 100:.1f}%)",
                            vstate,
                        )
                        vstate.setdefault("exec_weights", {})[sym] = 0.0
                        vstate.setdefault("positions", {}).pop(sym, None)
                        closed_events.append(
                            {
                                "strategy": trade.strategy,
                                "symbol": sym,
                                "direction": trade.direction,
                                "entry": entry,
                                "exit": px,
                                "ret_pct": round(ret * 100.0, 2),
                                "pnl": round(pnl, 4),
                            }
                        )
                        logger.warning(
                            "[%s] %s emergency stop triggered: %s ret=%.2f%% pnl=%.2f USD",
                            sym,
                            trade.strategy,
                            trade.direction,
                            ret * 100.0,
                            pnl,
                        )
            if closed_events:
                db.commit()
                self._save_state()
            return {"status": "ok", "checked": sum(len(m) for m in open_by_var.values()), "stopped": len(closed_events), "events": closed_events}
        finally:
            db.close()

    async def evaluate_once(self, *, force: bool = False) -> Dict[str, Any]:
        """Run one daily rebalance evaluation across enabled TSMOM_V2 variants."""
        if not tsmom_v2_paper_enabled():
            return {"status": "disabled"}

        if not binance_dry_run_active():
            logger.error("TSMOM_V2 REFUSED: BINANCE_DRY_RUN must be true (paper-only strategy)")
            return {"status": "refused", "reason": "BINANCE_DRY_RUN is not true"}

        variants = tsmom_v2_variants()
        if not variants:
            return {"status": "no_variants"}

        sym_map = resolve_execution_symbols()
        exec_symbols = [sym_map[b] for b in TSMOM_V2_BASE_ASSETS]

        async with httpx.AsyncClient(timeout=20.0) as client:
            bar_results = await asyncio.gather(
                *(fetch_closed_daily_bars(sym, limit=220, client=client) for sym in exec_symbols),
                return_exceptions=True,
            )
            latest_prices = await fetch_latest_prices(exec_symbols, client=client)

        panel: Dict[str, pd.DataFrame] = {}
        for sym, res in zip(exec_symbols, bar_results):
            if isinstance(res, Exception) or res is None or res.empty:
                logger.warning("TSMOM_V2: failed to load closed 1d bars for %s", sym)
                continue
            panel[sym] = res

        if not panel:
            return {"status": "error", "reason": "no daily bars available"}

        from backend.database.connection import SessionLocal

        summary: Dict[str, Any] = {"status": "ok", "variants": {}}
        smooth_enabled = tsmom_v2_smooth_risk_enabled()

        db = SessionLocal()
        try:
            for variant in variants:
                spec: VariantSpec = VARIANT_SPECS[variant]
                vstate = self._ensure_variant_state(variant)

                target_df, exec_df, sig_df, vol_df = compute_variant_weights(panel, exec_symbols, spec)
                if exec_df.empty:
                    summary["variants"][variant] = {"status": "no_data"}
                    continue

                bar_date = str(exec_df.index[-1])
                if not force and vstate.get("last_bar_date") == bar_date:
                    summary["variants"][variant] = {
                        "status": "already_evaluated",
                        "bar_date": bar_date,
                        "positions": vstate.get("positions", {}),
                    }
                    continue

                open_trades = self._get_open_trades(db, spec.strategy_name)

                unrealized = 0.0
                for sym, tr in open_trades.items():
                    px = latest_prices.get(sym) or (float(panel[sym]["close"].iloc[-1]) if sym in panel else float(tr.entry_price or 0.0))
                    qty = float(tr.quantity or 0.0)
                    entry = float(tr.entry_price or 0.0)
                    if tr.direction == "BUY":
                        unrealized += (px - entry) * qty
                    else:
                        unrealized += (entry - px) * qty

                initial_sleeve = float(vstate.get("sleeve_initial_usd", tsmom_v2_sleeve_usd()))
                realized = float(vstate.get("realized_pnl_usd", 0.0))
                sleeve_equity = max(100.0, initial_sleeve + realized + unrealized)
                sleeve_peak = max(float(vstate.get("sleeve_peak_equity_usd", initial_sleeve)), sleeve_equity)
                vstate["sleeve_equity_usd"] = round(sleeve_equity, 4)
                vstate["sleeve_peak_equity_usd"] = round(sleeve_peak, 4)
                vstate["unrealized_pnl_usd"] = round(unrealized, 4)

                if smooth_enabled:
                    sr: SmoothRiskState = compute_smooth_risk_multiplier(
                        trade_r_history=vstate.get("trade_r_history") or [],
                        sleeve_equity=sleeve_equity,
                        sleeve_peak_equity=sleeve_peak,
                        prev_active_mult=float(vstate.get("smooth_risk_mult", 1.0)),
                    )
                    smooth_mult = sr.active_mult
                    vstate["smooth_risk_mult"] = round(sr.active_mult, 6)
                    vstate["smooth_risk"] = {
                        "enabled": True,
                        "active_mult": round(sr.active_mult, 6),
                        "target_mult": round(sr.target_mult, 6),
                        "vol_mult": round(sr.vol_mult, 6),
                        "dd_mult": round(sr.dd_mult, 6),
                        "current_dd_pct": round(sr.current_dd * 100.0, 3),
                        "rebalanced": sr.rebalanced,
                        "n_trades_used": sr.n_trades_used,
                        "rolling_r_vol": round(sr.rolling_r_vol, 4) if sr.rolling_r_vol is not None else None,
                    }
                else:
                    smooth_mult = 1.0
                    vstate["smooth_risk_mult"] = 1.0
                    vstate["smooth_risk"] = {"enabled": False, "active_mult": 1.0}

                actions: List[Dict[str, Any]] = []
                positions_snapshot: Dict[str, Any] = {}
                target_w_map: Dict[str, float] = {}
                exec_w_map: Dict[str, float] = {}

                for sym in exec_symbols:
                    if sym not in panel:
                        continue
                    px = latest_prices.get(sym) or float(panel[sym]["close"].iloc[-1])
                    raw_target_w = float(target_df.loc[bar_date, sym])
                    sig_val = float(sig_df.loc[bar_date, sym]) if pd.notna(sig_df.loc[bar_date, sym]) else 0.0
                    vol_val = float(vol_df.loc[bar_date, sym]) if pd.notna(vol_df.loc[bar_date, sym]) else 0.0

                    eff_target_w = raw_target_w * smooth_mult
                    target_w_map[sym] = round(eff_target_w, 6)

                    existing = open_trades.get(sym)
                    if existing is not None:
                        sign_cur = 1.0 if existing.direction == "BUY" else -1.0
                        cur_notional = sign_cur * float(existing.quantity or 0.0) * px
                        prev_w = cur_notional / sleeve_equity
                    else:
                        cur_notional = 0.0
                        prev_w = 0.0

                    sign_flip = (prev_w * eff_target_w) < 0
                    exit_flat = (eff_target_w == 0.0) and (existing is not None)
                    band = spec.turnover_buf * max(abs(eff_target_w), 0.05)
                    needs_rebal = sign_flip or exit_flat or (abs(eff_target_w - prev_w) > band)

                    desired_notional = eff_target_w * sleeve_equity
                    min_notional = DEFAULT_MIN_NOTIONALS.get(sym, 20.0)

                    if abs(desired_notional) < min_notional:
                        if existing is not None and (exit_flat or sign_flip or abs(eff_target_w) < 1e-6):
                            pnl = self._close_paper_trade(db, existing, px, f"rebalance_flat bar={bar_date}", vstate)
                            actions.append({"symbol": sym, "action": "close_flat", "pnl": round(pnl, 4)})
                            exec_w_map[sym] = 0.0
                        elif existing is not None:
                            exec_w_map[sym] = round(prev_w, 6)
                            positions_snapshot[sym] = {
                                "side": existing.direction,
                                "quantity": round(float(existing.quantity), 8),
                                "entry_price": round(float(existing.entry_price), 4),
                                "mark_price": round(px, 4),
                                "notional_usd": round(abs(cur_notional), 2),
                                "target_weight": round(eff_target_w, 6),
                                "exec_weight": round(prev_w, 6),
                                "signal": round(sig_val, 4),
                                "yz_vol": round(vol_val, 4),
                            }
                        else:
                            exec_w_map[sym] = 0.0
                            if abs(eff_target_w) > 0:
                                logger.info(
                                    "[%s] %s skip open: desired notional %.2f USD < min_notional %.2f USD (w=%+.4f)",
                                    sym,
                                    spec.strategy_name,
                                    abs(desired_notional),
                                    min_notional,
                                    eff_target_w,
                                )
                        continue

                    if not needs_rebal and existing is not None:
                        exec_w_map[sym] = round(prev_w, 6)
                        positions_snapshot[sym] = {
                            "side": existing.direction,
                            "quantity": round(float(existing.quantity), 8),
                            "entry_price": round(float(existing.entry_price), 4),
                            "mark_price": round(px, 4),
                            "notional_usd": round(abs(cur_notional), 2),
                            "target_weight": round(eff_target_w, 6),
                            "exec_weight": round(prev_w, 6),
                            "signal": round(sig_val, 4),
                            "yz_vol": round(vol_val, 4),
                        }
                        continue

                    reason = "initial_open" if existing is None else ("signal_flip" if sign_flip else "rebalance_resize")
                    if existing is not None:
                        self._close_paper_trade(db, existing, px, f"{reason} bar={bar_date}", vstate)

                    new_dir = "BUY" if desired_notional > 0 else "SELL"
                    new_qty = abs(desired_notional) / px
                    note = (
                        f"{spec.strategy_name} {reason} bar={bar_date} "
                        f"sig={sig_val:+.3f} yz_vol={vol_val:.3f} "
                        f"raw_w={raw_target_w:+.4f} smooth={smooth_mult:.3f} eff_w={eff_target_w:+.4f} "
                        f"notional={abs(desired_notional):.2f}USD"
                    )
                    self._open_paper_trade(db, spec.strategy_name, sym, new_dir, new_qty, px, note)
                    exec_w_map[sym] = round(eff_target_w, 6)
                    positions_snapshot[sym] = {
                        "side": new_dir,
                        "quantity": round(new_qty, 8),
                        "entry_price": round(px, 4),
                        "mark_price": round(px, 4),
                        "notional_usd": round(abs(desired_notional), 2),
                        "target_weight": round(eff_target_w, 6),
                        "exec_weight": round(eff_target_w, 6),
                        "signal": round(sig_val, 4),
                        "yz_vol": round(vol_val, 4),
                    }
                    actions.append(
                        {
                            "symbol": sym,
                            "action": reason,
                            "side": new_dir,
                            "notional_usd": round(abs(desired_notional), 2),
                            "target_weight": round(eff_target_w, 6),
                            "price": round(px, 4),
                        }
                    )
                    logger.info(
                        "[%s] %s PAPER %s %s qty=%.6f px=%.4f notional=%.2f USD w=%+.4f (sig=%+.2f, yz=%.2f, smooth=%.3f)",
                        sym,
                        spec.strategy_name,
                        reason.upper(),
                        new_dir,
                        new_qty,
                        px,
                        abs(desired_notional),
                        eff_target_w,
                        sig_val,
                        vol_val,
                        smooth_mult,
                    )

                vstate["last_bar_date"] = bar_date
                vstate["last_rebalance_utc"] = datetime.now(timezone.utc).isoformat()
                vstate["target_weights"] = target_w_map
                vstate["exec_weights"] = exec_w_map
                vstate["positions"] = positions_snapshot

                summary["variants"][variant] = {
                    "status": "rebalanced",
                    "strategy": spec.strategy_name,
                    "bar_date": bar_date,
                    "sleeve_equity_usd": vstate["sleeve_equity_usd"],
                    "smooth_risk": vstate["smooth_risk"],
                    "actions": actions,
                    "positions": positions_snapshot,
                }

            db.commit()
            self._save_state()
        finally:
            db.close()

        return summary

    def get_status(self) -> Dict[str, Any]:
        """Return full side-by-side status and performance comparison for V16 and V17."""
        from backend.database.connection import SessionLocal
        from backend.database.models import Trade

        out_variants: Dict[str, Any] = {}
        db = SessionLocal()
        try:
            for variant in ("V16", "V17"):
                spec = VARIANT_SPECS[variant]
                vstate = self._state.get("variants", {}).get(variant, {})
                closed_rows = (
                    db.query(Trade)
                    .filter(Trade.strategy == spec.strategy_name, Trade.status == "closed")
                    .all()
                )
                open_rows = (
                    db.query(Trade)
                    .filter(Trade.strategy == spec.strategy_name, Trade.status.in_(["open", "filled"]))
                    .all()
                )
                pnls = [float(r.pnl or 0.0) for r in closed_rows]
                wins = [p for p in pnls if p > 0]
                losses = [p for p in pnls if p < 0]
                out_variants[variant] = {
                    "strategy": spec.strategy_name,
                    "last_bar_date": vstate.get("last_bar_date"),
                    "last_rebalance_utc": vstate.get("last_rebalance_utc"),
                    "sleeve_initial_usd": vstate.get("sleeve_initial_usd", tsmom_v2_sleeve_usd()),
                    "sleeve_equity_usd": vstate.get("sleeve_equity_usd", tsmom_v2_sleeve_usd()),
                    "sleeve_peak_equity_usd": vstate.get("sleeve_peak_equity_usd", tsmom_v2_sleeve_usd()),
                    "realized_pnl_usd": round(sum(pnls), 4),
                    "unrealized_pnl_usd": vstate.get("unrealized_pnl_usd", 0.0),
                    "smooth_risk": vstate.get("smooth_risk", {}),
                    "open_positions_count": len(open_rows),
                    "positions": vstate.get("positions", {}),
                    "closed_trades": len(closed_rows),
                    "win_rate_pct": round(100.0 * len(wins) / len(pnls), 2) if pnls else None,
                    "profit_factor": round(sum(wins) / abs(sum(losses)), 3) if losses else (None if not wins else 999.0),
                }
        finally:
            db.close()

        return {
            "enabled": tsmom_v2_paper_enabled(),
            "binance_dry_run": binance_dry_run_active(),
            "variants_enabled": tsmom_v2_variants(),
            "sleeve_usd": tsmom_v2_sleeve_usd(),
            "smooth_risk_enabled": tsmom_v2_smooth_risk_enabled(),
            "emergency_stop_pct": tsmom_v2_emergency_stop_pct(),
            "variants": out_variants,
        }

    def _seconds_until_next_rebalance(self) -> float:
        hour = _env_int("TSMOM_V2_REBAL_HOUR_UTC", 0)
        minute = _env_int("TSMOM_V2_REBAL_MINUTE_UTC", 2)
        now = datetime.now(timezone.utc)
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target = target + timedelta(days=1)
        return max(30.0, (target - now).total_seconds())

    async def run_loop(self) -> None:
        logger.info(
            "TSMOM_V2 paper service starting (enabled=%s, variants=%s, sleeve=%.0f USD, smooth_risk=%s, dry_run=%s)",
            tsmom_v2_paper_enabled(),
            ",".join(tsmom_v2_variants()),
            tsmom_v2_sleeve_usd(),
            tsmom_v2_smooth_risk_enabled(),
            binance_dry_run_active(),
        )
        try:
            res = await self.evaluate_once(force=False)
            logger.info("TSMOM_V2 startup evaluation: %s", res.get("status"))
        except Exception as err:
            logger.error("TSMOM_V2 startup evaluation error: %s", err, exc_info=True)

        while True:
            wait_s = self._seconds_until_next_rebalance()
            deadline = datetime.now(timezone.utc) + timedelta(seconds=wait_s)
            while datetime.now(timezone.utc) < deadline:
                sleep_chunk = min(300.0, max(5.0, (deadline - datetime.now(timezone.utc)).total_seconds()))
                await asyncio.sleep(sleep_chunk)
                try:
                    await self.check_emergency_stops()
                except Exception as err:
                    logger.warning("TSMOM_V2 emergency stop check error: %s", err)
            try:
                res = await self.evaluate_once(force=False)
                logger.info("TSMOM_V2 daily rebalance complete: %s", res.get("status"))
            except Exception as err:
                logger.error("TSMOM_V2 daily rebalance error: %s", err, exc_info=True)


tsmom_v2_service = TSMOMV2Service()

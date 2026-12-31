"""Unit tests for 2026-12-31 QuantumTrade P0/P1 audit fixes."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch
import asyncio
import time

import pytest

from backend.services.decision_engine import compute_sl_tp_levels
from backend.services.portfolio_risk_manager import is_shadow_strategy
from backend.services.signal_candidate_engine import (
    CandidateStatus,
    SignalCandidateEngine,
)
from backend.services.strategy_mandate import clear_mandate_cache, evaluate_strategy_mandate


def _make_bars(n: int, base: float = 100.0, step: float = 0.0):
    bars = []
    for i in range(n):
        c = base + i * step
        bars.append({
            "time": 1_700_000_000 + i * 3600,
            "open": c - 0.5,
            "high": c + 1.0,
            "low": c - 1.0,
            "close": c,
            "volume": 100.0,
        })
    return bars


# P0-1a: cTrader Donchian H1 uses latest closed bar (no double bars[:-1])
def test_p0_1a_ctrader_donchian_uses_latest_closed_bar():
    engine = SignalCandidateEngine()
    bars = _make_bars(25, base=100.0)
    # Latest bar (bars[-1]) breaks out above prior 20 highs (101.0)
    bars[-1]["close"] = 105.0
    bars[-1]["high"] = 105.5
    feats = {"atr": 2.0, "last_close": 105.0}

    with patch(
        "backend.services.signal_candidate_engine.ctrader_service.get_trendbars",
        return_value=bars,
    ):
        asyncio.run(engine._attach_stop_atr("BTCUSD", "ctrader", feats))

    assert feats["h1_close"] == 105.0
    assert feats["h1_bar_ts"] == bars[-1]["time"]
    assert feats["h1_prev20_high"] == 101.0


# P0-1b: _donchian_h1_fired is NOT written before acceptance
def test_p0_1b_donchian_fired_not_written_in_evaluator(monkeypatch):
    monkeypatch.setenv("DONCHIAN_H1_LIVE_ENABLED", "true")
    monkeypatch.setenv("DONCHIAN_H1_SYMBOLS", "BTCUSD,ETHUSD")
    engine = SignalCandidateEngine()
    feats = {
        "last_close": 101.5,
        "stop_atr": 2.0,
        "atr": 2.0,
        "h1_close": 101.5,
        "h1_prev20_high": 101.0,
        "h1_prev20_low": 95.0,
        "h1_ema50": 98.0,
        "h1_bar_ts": 1700099999,
    }
    sig1 = engine._evaluate_donchian_h1("BTCUSD", feats, "ctrader")
    assert sig1 is not None
    assert sig1["direction"] == "BUY"
    # Not marked yet — a retry on the same bar still evaluates
    sig2 = engine._evaluate_donchian_h1("BTCUSD", feats, "ctrader")
    assert sig2 is not None
    # Once accepted and marked, same bar is suppressed
    engine._mark_donchian_h1_fired("BTCUSD", sig1["h1_bar_ts"])
    sig3 = engine._evaluate_donchian_h1("BTCUSD", feats, "ctrader")
    assert sig3 is None


# P0-1c: 0.6xATR drift veto on Donchian H1
def test_p0_1c_donchian_drift_veto(monkeypatch):
    monkeypatch.setenv("DONCHIAN_H1_LIVE_ENABLED", "true")
    monkeypatch.setenv("DONCHIAN_H1_SYMBOLS", "BTCUSD,ETHUSD")
    monkeypatch.setenv("DONCHIAN_H1_MAX_DRIFT_ATR", "0.6")
    engine = SignalCandidateEngine()

    # BUY drift = 102.5 - 101.0 = 1.5 > 0.6 * 2.0 (1.2) -> veto
    feats_far = {
        "last_close": 102.5,
        "stop_atr": 2.0,
        "atr": 2.0,
        "h1_close": 102.5,
        "h1_prev20_high": 101.0,
        "h1_prev20_low": 95.0,
        "h1_ema50": 98.0,
        "h1_bar_ts": 1700099901,
    }
    assert engine._evaluate_donchian_h1("BTCUSD", feats_far, "ctrader") is None

    # BUY drift = 102.0 - 101.0 = 1.0 <= 1.2 -> accepted
    feats_ok = dict(feats_far, last_close=102.0, h1_close=102.0)
    sig = engine._evaluate_donchian_h1("BTCUSD", feats_ok, "ctrader")
    assert sig is not None and sig["direction"] == "BUY"

    # SELL drift = 95.0 - 93.5 = 1.5 > 1.2 -> veto
    feats_sell_far = {
        "last_close": 93.5,
        "stop_atr": 2.0,
        "atr": 2.0,
        "h1_close": 93.5,
        "h1_prev20_high": 101.0,
        "h1_prev20_low": 95.0,
        "h1_ema50": 98.0,
        "h1_bar_ts": 1700099902,
    }
    assert engine._evaluate_donchian_h1("BTCUSD", feats_sell_far, "ctrader") is None


# P0-2a: Canonical exposure (no ETHUSDT vs ETHUSD double-count)
def test_p0_2a_canonical_currency_exposure_no_double_count():
    engine = SignalCandidateEngine()
    with patch(
        "backend.services.signal_candidate_engine.ctrader_service.get_positions",
        return_value=[{"symbol": "ETHUSD", "direction": "BUY"}],
    ), patch(
        "backend.services.signal_candidate_engine.open_ctrader_db_positions",
        return_value=[{"symbol": "ETHUSDT", "direction": "BUY"}],
    ):
        exp = engine._open_ctrader_currency_exposure()
    assert exp["ETH"] == 1.0
    assert exp["USD"] == -1.0


# P0-2b: Profitable executed twin does not block same-direction re-arm
def test_p0_2b_profitable_twin_not_blocked():
    engine = SignalCandidateEngine()
    now = int(time.time())
    engine.candidates = {
        "win-1": {
            "id": "win-1",
            "symbol": "BTCUSD",
            "strategy": "DONCHIAN_H1_BREAKOUT",
            "direction": "BUY",
            "status": CandidateStatus.EXECUTED,
            "executed_at": datetime.fromtimestamp(now - 600, tz=timezone.utc).isoformat(),
            "pnl": 15.25,
        }
    }
    assert engine._has_recent_executed_twin("BTCUSD", "DONCHIAN_H1_BREAKOUT", "BUY", now_ts=now) is False

    # Losing twin still blocks
    engine.candidates["win-1"]["pnl"] = -10.0
    assert engine._has_recent_executed_twin("BTCUSD", "DONCHIAN_H1_BREAKOUT", "BUY", now_ts=now) is True


# P0-2c: SL cooldown only when pnl < 0 (not on winning SL/TP close)
def test_p0_2c_sl_cooldown_only_on_loss():
    from backend.services.ctrader_trade_sync import reconcile_ctrader_positions
    from backend.database.connection import Base, engine as db_engine, SessionLocal
    from backend.database.models import Trade

    # Test with an in-memory sqlite session
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    mem_eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(mem_eng)
    Session = sessionmaker(bind=mem_eng)
    db = Session()
    try:
        t_win = Trade(
            symbol="BTCUSD",
            direction="BUY",
            quantity=0.01,
            entry_price=50000.0,
            stop_loss=49000.0,
            take_profit=52000.0,
            status="open",
            broker="ctrader",
            broker_position_id="pos-win-1",
            strategy="DONCHIAN_H1_BREAKOUT",
            timestamp=datetime.utcnow() - timedelta(hours=2),
        )
        t_loss = Trade(
            symbol="ETHUSD",
            direction="BUY",
            quantity=0.10,
            entry_price=2500.0,
            stop_loss=2400.0,
            take_profit=2700.0,
            status="open",
            broker="ctrader",
            broker_position_id="pos-loss-1",
            strategy="DONCHIAN_H1_BREAKOUT",
            timestamp=datetime.utcnow() - timedelta(hours=2),
        )
        db.add_all([t_win, t_loss])
        db.commit()

        class FakeBroker:
            def get_recent_deal(self, position_id=None, symbol=None):
                if str(position_id) == "pos-win-1":
                    return {"position_id": "pos-win-1", "symbol": "BTCUSD", "closed_volume": 1, "execution_price": 52000.0, "net_profit": 20.0, "close_type": "SL_TP"}
                if str(position_id) == "pos-loss-1":
                    return {"position_id": "pos-loss-1", "symbol": "ETHUSD", "closed_volume": 1, "execution_price": 2400.0, "net_profit": -10.0, "close_type": "SL_TP"}
                return None

        cooled = []
        with patch(
            "backend.services.signal_candidate_engine.signal_candidate_engine.set_symbol_cooldown",
            side_effect=lambda sym: cooled.append(sym),
        ):
            reconcile_ctrader_positions(
                db,
                [{"position_id": "pos-still-open", "symbol": "EURUSD", "direction": "BUY", "quantity": 0.01, "entry_price": 1.1000}],
                broker=FakeBroker(),
            )

        assert "BTCUSD" not in cooled
        assert "ETHUSD" in cooled
    finally:
        db.close()


# P0-2d: Risk-based lot cap allows ETHUSD > 0.20 lots to match BTCUSD risk
def test_p0_2d_risk_based_lot_cap_eth_vs_btc(monkeypatch):
    monkeypatch.setenv("CTRADER_MAX_LOTS", "0.20")
    monkeypatch.setenv("CTRADER_MAX_STOP_USD", "18.0")
    monkeypatch.setenv("CTRADER_HARD_MAX_LOTS", "10.0")
    engine = SignalCandidateEngine()

    with patch.object(engine, "_resolve_equity", return_value=10_000.0), patch.dict(
        engine.timing_config, {"default_risk_pct": 0.5}
    ), patch(
        "backend.services.signal_candidate_engine.ctrader_service.get_symbol_specification",
        return_value={"lot_size": 1.0, "pip_size": 0.01},
    ), patch(
        "backend.services.signal_candidate_engine.ctrader_service.lot_size_cents",
        return_value=100.0,
    ), patch(
        "backend.services.signal_candidate_engine.ctrader_service.min_volume_cents",
        return_value=1.0,
    ), patch(
        "backend.services.signal_candidate_engine.ctrader_service.step_volume_cents",
        return_value=1.0,
    ), patch(
        "backend.services.signal_candidate_engine.ctrader_service.units_per_lot",
        return_value=1.0,
    ), patch(
        "backend.services.signal_candidate_engine.ctrader_service.quote_to_usd_rate",
        return_value=1.0,
    ), patch(
        "backend.services.signal_candidate_engine.ctrader_service.calculate_pip_margin",
        return_value={"required_margin": 50.0, "pip_value": 0.01},
    ):
        # ETHUSD: stop_distance = 50 -> $18 max risk => 0.36 lots (> old 0.20 flat cap!)
        eth_size = engine._calculate_size("ETHUSD", 2500.0, 2450.0, "ctrader")
        # BTCUSD: stop_distance = 1500 -> $18 max risk => 0.01 lots
        btc_size = engine._calculate_size("BTCUSD", 90000.0, 88500.0, "ctrader")

    assert eth_size["lots"] == pytest.approx(0.36, abs=0.01)
    assert eth_size["actual_stop_usd"] == pytest.approx(18.0, abs=0.5)
    assert btc_size["actual_stop_usd"] <= 18.5


# P0-3: Mandate filter requires Trade.timestamp >= mandate start
def test_p0_3_mandate_filters_by_trade_timestamp(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from backend.database.connection import Base
    from backend.database.models import Trade

    monkeypatch.setenv("MANDATE_ENABLED", "true")
    monkeypatch.setenv("MANDATE_START_UTC", "2026-12-29T04:50:00Z")
    monkeypatch.setenv("MANDATE_MAX_LOSS_USD", "25.0")
    clear_mandate_cache()

    mem_eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(mem_eng)
    db = sessionmaker(bind=mem_eng)()
    try:
        # Old trade opened BEFORE mandate start, closed AFTER mandate start -> must be excluded
        old_trade = Trade(
            symbol="BTCUSD",
            direction="BUY",
            quantity=0.01,
            entry_price=50000.0,
            exit_price=47000.0,
            pnl=-30.0,
            status="closed",
            broker="ctrader",
            strategy="DONCHIAN_H1_BREAKOUT",
            timestamp=datetime(2026, 12, 28, 12, 0, 0),
            closed_at=datetime(2026, 12, 29, 6, 0, 0),
        )
        # New trade opened AFTER mandate start -> included
        new_trade = Trade(
            symbol="BTCUSD",
            direction="BUY",
            quantity=0.01,
            entry_price=50000.0,
            exit_price=51000.0,
            pnl=10.0,
            status="closed",
            broker="ctrader",
            strategy="DONCHIAN_H1_BREAKOUT",
            timestamp=datetime(2026, 12, 29, 7, 0, 0),
            closed_at=datetime(2026, 12, 29, 9, 0, 0),
        )
        db.add_all([old_trade, new_trade])
        db.commit()

        status = evaluate_strategy_mandate("DONCHIAN_H1_BREAKOUT", broker="ctrader", db=db, use_cache=False)
        assert status.closed_trades == 1
        assert status.net_pnl_usd == 10.0
        assert status.revoked is False
    finally:
        db.close()


# P0-4: compute_sl_tp_levels does not silently widen strategy SL
def test_p0_4_no_silent_sl_widening():
    bars = _make_bars(20, base=100.0)
    cfg = SimpleNamespace(atr_period=14, sl_atr_mult=1.75, tp_atr_mult=2.5)
    # Tight BUY stop at 99.0 (ATR is 2.0 -> 1.75*ATR = 3.5 -> old code widened to 96.5)
    sl_buy, _ = compute_sl_tp_levels(bars, "BUY", 100.0, cfg, signal_sl=99.0, signal_tp=106.0)
    assert sl_buy == 99.0

    # Tight SELL stop at 101.0 (old code widened to 103.5)
    sl_sell, _ = compute_sl_tp_levels(bars, "SELL", 100.0, cfg, signal_sl=101.0, signal_tp=94.0)
    assert sl_sell == 101.0

    # Wrong-side signal_sl falls back to ATR
    sl_bad_buy, _ = compute_sl_tp_levels(bars, "BUY", 100.0, cfg, signal_sl=102.0)
    assert sl_bad_buy < 100.0
    sl_bad_sell, _ = compute_sl_tp_levels(bars, "SELL", 100.0, cfg, signal_sl=98.0)
    assert sl_bad_sell > 100.0


# P1-f: Slingshot BUY-only, EURUSD in shadow mode
def test_p1_f_slingshot_eurusd_shadow_and_buy_only(monkeypatch):
    monkeypatch.setenv("SLINGSHOT_LIVE_ENABLED", "true")
    monkeypatch.setenv("SLINGSHOT_LIVE_DIRECTIONS", "BUY")
    monkeypatch.delenv("SLINGSHOT_LIVE_SYMBOLS", raising=False)
    monkeypatch.setenv("MANDATE_ENABLED", "false")
    monkeypatch.setenv("KELLY_PAUSE_ENABLED", "false")

    assert is_shadow_strategy("SLINGSHOT_PULLBACK_REENTRY", direction="BUY", symbol="EURUSD") is True
    assert is_shadow_strategy("SLINGSHOT_PULLBACK_REENTRY", direction="SELL", symbol="BTCUSD") is True
    assert is_shadow_strategy("SLINGSHOT_PULLBACK_REENTRY", direction="BUY", symbol="BTCUSD") is False
    assert is_shadow_strategy("SLINGSHOT_PULLBACK_REENTRY", direction="BUY", symbol="ETHUSD") is False

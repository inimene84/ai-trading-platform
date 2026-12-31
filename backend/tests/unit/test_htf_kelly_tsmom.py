"""Unit tests for HTF filter, 0.5% risk override + 0.75% min-vol cap,
rolling 1/4-Kelly pause, and TSMOM_LS_VOL signal & sizing.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database.models import Base, Trade
from backend.services.kelly_pause import (
    clear_kelly_cache,
    compute_quarter_kelly,
    evaluate_kelly_pause,
    is_kelly_paused,
)
from backend.services.portfolio_risk_manager import is_shadow_strategy
from backend.services.signal_candidate_engine import SignalCandidateEngine
from backend.services.strategy_mandate import get_mandate_run_cards
from backend.services.tsmom_ls_service import (
    compute_tsmom_signal,
    compute_tsmom_size,
)


def _mem_session():
    eng = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng)


def _make_h1_bars(n: int, start_px: float, step: float, spread: float = 10.0):
    bars = []
    t0 = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
    for i in range(n):
        c = start_px + i * step
        bars.append({
            "date": (t0 + timedelta(hours=i)).isoformat(),
            "open": c - step * 0.5,
            "high": c + spread,
            "low": c - spread,
            "close": c,
            "volume": 100.0,
        })
    return bars


def _make_d1_bars(n: int, start_px: float, step: float, spread: float = 200.0):
    bars = []
    t0 = datetime(2026, 8, 1, 0, 0, tzinfo=timezone.utc)
    for i in range(n):
        c = start_px + i * step
        bars.append({
            "date": (t0 + timedelta(days=i)).strftime("%Y-%m-%d"),
            "open": c - step * 0.5,
            "high": c + spread,
            "low": c - spread,
            "close": c,
            "volume": 1000.0,
        })
    return bars


def test_htf_filter_allows_aligned_and_vetoes_countertrend_or_high_vol(monkeypatch, caplog):
    eng = SignalCandidateEngine()
    monkeypatch.setenv("HTF_FILTER_ENABLED", "true")
    monkeypatch.setenv("HTF_FILTER_STRATEGIES", "DONCHIAN_H1_BREAKOUT,SLINGSHOT_PULLBACK_REENTRY")
    monkeypatch.setenv("HTF_FILTER_MAX_ATR_PCT", "0.022")

    # Uptrend: EMA200 > EMA480, low ATR/price
    up_bars = _make_h1_bars(550, 40000.0, 20.0, spread=100.0)
    up_ind = eng._compute_htf_indicators(up_bars)
    assert up_ind is not None
    assert up_ind["h1_ema200"] > up_ind["h1_ema480"]
    assert up_ind["h1_atr_pct"] < 0.022
    assert eng._evaluate_htf_filter("BTCUSD", "DONCHIAN_H1_BREAKOUT", "BUY", up_ind) is None
    assert eng._evaluate_htf_filter("BTCUSD", "DONCHIAN_H1_BREAKOUT", "SELL", up_ind) is not None

    # High vol veto (ATR/price >= 2.2%)
    high_vol = dict(up_ind, h1_atr_pct=0.025)
    assert eng._evaluate_htf_filter("BTCUSD", "SLINGSHOT_PULLBACK_REENTRY", "BUY", high_vol) is not None

    # Untracked strategy (STRADDLE / MACRO) is never vetoed
    assert eng._evaluate_htf_filter("BTCUSD", "STRADDLE_VOLATILITY_BRACKET", "SELL", up_ind) is None
    assert eng._evaluate_htf_filter("BTCUSD", "MACRO_EVENT_POST_REACTION", "SELL", up_ind) is None

    # Disabled by flag -> never vetoed
    monkeypatch.setenv("HTF_FILTER_ENABLED", "false")
    assert eng._evaluate_htf_filter("BTCUSD", "DONCHIAN_H1_BREAKOUT", "SELL", up_ind) is None


def test_strategy_risk_override_and_min_vol_cap(monkeypatch):
    eng = SignalCandidateEngine()
    monkeypatch.setenv("STRATEGY_RISK_PCT_OVERRIDES", "DONCHIAN_H1_BREAKOUT:0.5,SLINGSHOT_PULLBACK_REENTRY:0.5")
    monkeypatch.setenv("STRATEGY_MIN_VOL_MAX_RISK_PCT", "0.75")
    monkeypatch.setattr(eng, "_resolve_equity", lambda broker: 832.0)

    import backend.services.signal_candidate_engine as sce_mod
    mock_ct = MagicMock()
    mock_ct.get_symbol_specification.return_value = {"lot_size": 1.0, "pip_size": 1.0}
    mock_ct.lot_size_cents.return_value = 100.0
    mock_ct.min_volume_cents.return_value = 1.0
    mock_ct.step_volume_cents.return_value = 1.0
    mock_ct.units_per_lot.return_value = 1.0
    mock_ct.quote_to_usd_rate.return_value = 1.0
    mock_ct.calculate_pip_margin.return_value = {"required_margin": 10.0, "pip_value": 1.0}
    monkeypatch.setattr(sce_mod, "ctrader_service", mock_ct)

    # 0.5% of 832 = 4.16. With SL=500, raw_lots=0.0083 < min_lots=0.01.
    # min_lots risk = 5.00 = 0.60% <= 0.75% -> ALLOWED at 0.01
    ok_sz = eng._calculate_size("BTCUSD", 50000.0, 49500.0, "ctrader", strategy="DONCHIAN_H1_BREAKOUT")
    assert ok_sz["lots"] == pytest.approx(0.01)
    assert ok_sz["skip_reason"] is None

    # With SL=850, min_lots risk = 8.50 = 1.02% > 0.75% -> SKIPPED
    skip_sz = eng._calculate_size("BTCUSD", 50000.0, 49150.0, "ctrader", strategy="DONCHIAN_H1_BREAKOUT")
    assert skip_sz["skip_reason"] is not None
    assert "MIN_VOL_RISK_CAP" in skip_sz["skip_reason"]

    # MACRO strategy is untouched (uses default_risk_pct, no skip_reason)
    macro_sz = eng._calculate_size("BTCUSD", 50000.0, 49150.0, "ctrader", strategy="MACRO_EVENT_POST_REACTION")
    assert macro_sz["skip_reason"] is None


def test_kelly_pause_warmup_dedupe_predeploy_ignore_and_shadow_hook(monkeypatch):
    Session = _mem_session()
    monkeypatch.setattr("backend.database.connection.SessionLocal", Session)
    clear_kelly_cache()
    deploy_dt = datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setenv("KELLY_PAUSE_ENABLED", "true")
    monkeypatch.setenv("KELLY_WINDOW", "30")
    monkeypatch.setenv("KELLY_MIN_TRADES", "20")
    monkeypatch.setenv("KELLY_START_UTC", deploy_dt.isoformat())
    monkeypatch.setenv("MANDATE_ENABLED", "false")
    monkeypatch.setenv("SLINGSHOT_LIVE_ENABLED", "true")
    monkeypatch.setenv("SLINGSHOT_LIVE_DIRECTIONS", "BUY")
    monkeypatch.setenv("SLINGSHOT_LIVE_SYMBOLS", "BTCUSD,ETHUSD")

    db = Session()
    # 25 pre-deploy losing trades -> MUST be ignored!
    for i in range(25):
        db.add(Trade(
            symbol="BTCUSD", direction="BUY", quantity=0.01, entry_price=50000.0,
            status="closed", pnl=-5.0, strategy="DONCHIAN_H1_BREAKOUT",
            broker="ctrader", broker_position_id=f"pre-{i}",
            timestamp=(deploy_dt - timedelta(hours=2 + i)).replace(tzinfo=None),
            closed_at=(deploy_dt - timedelta(hours=1 + i)).replace(tzinfo=None),
        ))
    # 19 post-deploy losing trades + 3 duplicate position_ids -> still < 20 (WARMUP)
    for i in range(19):
        db.add(Trade(
            symbol="BTCUSD", direction="BUY", quantity=0.01, entry_price=50000.0,
            status="closed", pnl=-4.0, strategy="DONCHIAN_H1_BREAKOUT",
            broker="ctrader", broker_position_id=f"post-{i}",
            timestamp=(deploy_dt + timedelta(minutes=10 + i)).replace(tzinfo=None),
            closed_at=(deploy_dt + timedelta(minutes=20 + i)).replace(tzinfo=None),
        ))
    for dup in range(3):
        db.add(Trade(
            symbol="BTCUSD", direction="BUY", quantity=0.01, entry_price=50000.0,
            status="closed", pnl=-4.0, strategy="DONCHIAN_H1_BREAKOUT",
            broker="ctrader", broker_position_id="post-0",
            timestamp=(deploy_dt + timedelta(minutes=50 + dup)).replace(tzinfo=None),
            closed_at=(deploy_dt + timedelta(minutes=60 + dup)).replace(tzinfo=None),
        ))
    db.commit()

    st = evaluate_kelly_pause("DONCHIAN_H1_BREAKOUT", broker="ctrader", db=db)
    assert st.state == "WARMUP"
    assert st.closed_trades == 19
    assert st.paused is False

    # 20th unique post-deploy losing trade -> PAUSED_SHADOW
    db.add(Trade(
        symbol="BTCUSD", direction="BUY", quantity=0.01, entry_price=50000.0,
        status="closed", pnl=-4.0, strategy="DONCHIAN_H1_BREAKOUT",
        broker="ctrader", broker_position_id="post-19",
        timestamp=(deploy_dt + timedelta(minutes=90)).replace(tzinfo=None),
        closed_at=(deploy_dt + timedelta(minutes=100)).replace(tzinfo=None),
    ))
    db.commit()
    clear_kelly_cache()

    st2 = evaluate_kelly_pause("DONCHIAN_H1_BREAKOUT", broker="ctrader", db=db)
    assert st2.state == "PAUSED_SHADOW"
    assert st2.paused is True
    assert st2.quarter_kelly <= 0.0
    assert is_shadow_strategy("DONCHIAN_H1_BREAKOUT", direction="BUY", symbol="BTCUSD") is True
    db.close()


def test_tsmom_signal_sizing_and_mandate_registration():
    # Downtrend -> SELL signal with all 5 lookbacks negative
    down_bars = _make_d1_bars(110, 80000.0, -250.0, spread=400.0)
    sig = compute_tsmom_signal(down_bars, now_utc=datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc))
    assert sig is not None
    assert sig["direction"] == "SELL"
    assert sig["signal"] == pytest.approx(-1.0)
    assert sig["stop_loss"] > sig["close"]
    assert sig["stop_pct"] <= 0.0601
    assert sig["take_profit"] is None

    # Sizing: respects 0.5% risk cap and 1x notional cap
    sz_ok = compute_tsmom_size(
        symbol="ETHUSD", entry_price=1640.0, stop_loss=1720.0, raw_weight=-0.5,
        equity=832.0, num_symbols=2, existing_tsmom_notional=0.0,
        units_per_lot=1.0, min_lots=0.01, step_lots=0.01, max_lots=0.20,
    )
    assert sz_ok["skip_reason"] is None
    assert sz_ok["lots"] >= 0.01
    assert sz_ok["risk_pct"] <= 0.501
    assert sz_ok["notional_usd"] <= 832.0

    # Sizing: when min_lots exceeds 0.5% risk cap -> skipped with reason
    sz_skip = compute_tsmom_size(
        symbol="BTCUSD", entry_price=51000.0, stop_loss=54000.0, raw_weight=-0.5,
        equity=832.0, num_symbols=2, existing_tsmom_notional=0.0,
        units_per_lot=1.0, min_lots=0.01, step_lots=0.01, max_lots=0.20,
    )
    assert sz_skip["lots"] == 0.0
    assert sz_skip["skip_reason"] is not None

    # Mandate run cards include TSMOM_LS_VOL
    cards = get_mandate_run_cards()
    assert any(c["strategy"] == "TSMOM_LS_VOL" for c in cards)

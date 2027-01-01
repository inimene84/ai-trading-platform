"""Regression tests for cTrader demo rollout:
1. Per-lot cTrader commission in venue_costs ($7/lot round-turn).
2. Vibe-inspired Strategy Mandate Guard (auto-demotes to SHADOW_ONLY on -$25 or 5 consec losses).
3. Selective SLINGSHOT_PULLBACK_REENTRY BUY live promotion (BTCUSD/ETHUSD/EURUSD/XAUUSD) while SELL stays shadow.
4. Dead-Asia 00-06 UTC session filter for FX/metals (crypto stays 24/7).
5. Actual dollar stop risk cap (CTRADER_MAX_STOP_USD) & Devil's Advocate >=75 0.5x dampener.
"""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.backtesting.venue_costs import default_cost_config, estimate_round_trip
from backend.database.models import Base, DevilsAdvocateEvent, Trade
from backend.services.portfolio_risk_manager import evaluate_entry, is_shadow_strategy
from backend.services.signal_candidate_engine import SignalCandidateEngine
from backend.services.strategy_mandate import (
    clear_mandate_cache,
    evaluate_strategy_mandate,
    get_mandate_run_cards,
)


def _mem_session():
    eng = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng)


def test_ctrader_per_lot_commission_in_venue_costs(monkeypatch):
    monkeypatch.setenv("BACKTEST_CTRADER_COMMISSION_PER_LOT", "7.0")
    cfg = default_cost_config("ctrader", "EURUSD")
    assert cfg.commission_per_lot == pytest.approx(7.0)
    res = estimate_round_trip(
        venue="ctrader",
        symbol="EURUSD",
        notional=6_000.0,
        side="BUY",
        lots=0.06,
        config=cfg,
    )
    assert res["lot_commission"] == pytest.approx(0.42)
    assert res["entry_fee"] == pytest.approx(0.21)
    assert res["exit_fee"] == pytest.approx(0.21)
    assert res["total"] == pytest.approx(res["entry_fee"] + res["exit_fee"] + res["spread"] + res["swap"])


def test_mandate_guard_auto_revokes_slingshot_to_shadow_on_loss_or_streak(monkeypatch):
    Session = _mem_session()
    monkeypatch.setattr("backend.database.connection.SessionLocal", Session)
    start_dt = datetime(2026, 12, 29, 4, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setenv("MANDATE_ENABLED", "true")
    monkeypatch.setenv("MANDATE_START_UTC", start_dt.isoformat())
    monkeypatch.setenv("MANDATE_MAX_LOSS_USD", "25.0")
    monkeypatch.setenv("MANDATE_MAX_CONSEC_LOSSES", "5")
    monkeypatch.setenv("SLINGSHOT_LIVE_ENABLED", "true")
    monkeypatch.setenv("SLINGSHOT_LIVE_DIRECTIONS", "BUY")
    monkeypatch.setenv("SLINGSHOT_LIVE_SYMBOLS", "BTCUSD,ETHUSD,EURUSD,XAUUSD")
    clear_mandate_cache()

    # Initially ACTIVE -> SLINGSHOT BUY on BTCUSD/BTCUSDT/XAUUSD is LIVE (not shadow)
    assert is_shadow_strategy("SLINGSHOT_PULLBACK_REENTRY", direction="BUY", symbol="BTCUSD") is False
    assert is_shadow_strategy("SLINGSHOT_PULLBACK_REENTRY", direction="BUY", symbol="BTCUSDT") is False
    assert is_shadow_strategy("SLINGSHOT_PULLBACK_REENTRY", direction="BUY", symbol="XAUUSD") is False
    # SELL and unlisted symbols remain SHADOW_ONLY
    assert is_shadow_strategy("SLINGSHOT_PULLBACK_REENTRY", direction="SELL", symbol="BTCUSD") is True
    assert is_shadow_strategy("SLINGSHOT_PULLBACK_REENTRY", direction="BUY", symbol="EURGBP") is True
    # PortfolioRiskManager also approves SLINGSHOT BUY when live slice enabled
    prm = evaluate_entry(
        symbol="BTCUSD", side="BUY", equity=900.0, proposed_notional=120.0,
        strategy="SLINGSHOT_PULLBACK_REENTRY", peak_equity=900.0, open_positions=[],
    )
    assert prm.allow is True

    with Session() as db:
        # Old pre-mandate loss + simulated loss must be ignored
        db.add(Trade(
            symbol="BTCUSD", direction="BUY", quantity=0.02, entry_price=90000.0,
            status="closed", pnl=-99.0, strategy="SLINGSHOT_PULLBACK_REENTRY",
            broker="ctrader", mode="demo",
            closed_at=(start_dt - timedelta(hours=2)).replace(tzinfo=None),
        ))
        db.add(Trade(
            symbol="BTCUSD", direction="BUY", quantity=0.02, entry_price=90000.0,
            status="closed", pnl=-99.0, strategy="SLINGSHOT_PULLBACK_REENTRY",
            broker="ctrader", mode="paper", broker_order_id="sim_ct_999",
            notes="placed (simulated)",
            closed_at=(start_dt + timedelta(minutes=10)).replace(tzinfo=None),
        ))
        db.commit()

    clear_mandate_cache()
    st0 = evaluate_strategy_mandate("SLINGSHOT_PULLBACK_REENTRY", broker="ctrader", use_cache=False)
    assert st0.revoked is False and st0.closed_trades == 0

    # Add 3 real demo losses totaling -$26.50 -> breaches -$25 mandate cap!
    with Session() as db:
        for idx, loss in enumerate((-9.5, -8.5, -8.5), start=1):
            db.add(Trade(
                symbol="EURUSD", direction="BUY", quantity=0.06, entry_price=1.07,
                status="closed", pnl=loss, strategy="SLINGSHOT_PULLBACK_REENTRY",
                broker="ctrader", mode="demo", broker_order_id=f"34000{idx}",
                closed_at=(start_dt + timedelta(minutes=20 * idx)).replace(tzinfo=None),
            ))
        db.commit()

    clear_mandate_cache()
    st1 = evaluate_strategy_mandate("SLINGSHOT_PULLBACK_REENTRY", broker="ctrader", use_cache=False)
    assert st1.revoked is True
    assert st1.state == "REVOKED_TO_SHADOW"
    assert st1.net_pnl_usd == pytest.approx(-26.5)
    # Now SLINGSHOT BUY automatically falls back to SHADOW_ONLY!
    assert is_shadow_strategy("SLINGSHOT_PULLBACK_REENTRY", direction="BUY", symbol="BTCUSD") is True
    cards = {c["strategy"]: c for c in get_mandate_run_cards()}
    assert cards["SLINGSHOT_PULLBACK_REENTRY"]["state"] == "REVOKED_TO_SHADOW"


def test_fx_dead_zone_session_filter_allows_crypto_24_7(monkeypatch):
    monkeypatch.setenv("CTRADER_FX_BLOCK_HOURS_UTC", "0-6")
    eng = SignalCandidateEngine()
    asia_3am = datetime(2026, 12, 29, 3, 30, tzinfo=timezone.utc)
    london_8am = datetime(2026, 12, 29, 8, 15, tzinfo=timezone.utc)

    assert eng._is_fx_session_blocked("EURUSD", "ctrader", now_dt=asia_3am) is True
    assert eng._is_fx_session_blocked("XAUUSD", "ctrader", now_dt=asia_3am) is True
    assert eng._is_fx_session_blocked("BTCUSD", "ctrader", now_dt=asia_3am) is False
    assert eng._is_fx_session_blocked("EURUSD", "ctrader", now_dt=london_8am) is False
    assert eng._is_fx_session_blocked("XAUUSD", "ctrader", now_dt=london_8am) is False


def test_devils_advocate_high_risk_dampens_size_smoothly(monkeypatch):
    Session = _mem_session()
    monkeypatch.setattr("backend.database.connection.SessionLocal", Session)
    monkeypatch.setenv("DEVILS_ADVOCATE_HIGH_RISK_DAMPEN", "true")

    eng = SignalCandidateEngine()
    assert eng._devils_advocate_size_mult("BTCUSDT", "BUY") == 1.0

    with Session() as db:
        db.add(DevilsAdvocateEvent(
            route="ctrader_demo",
            mode="demo",
            symbol="BTCUSD",
            direction="BUY",
            strategy="SLINGSHOT_PULLBACK_REENTRY",
            status="ok",
            verdict="skip",
            risk_score=78,
            created_at=datetime.now(timezone.utc),
        ))
        db.commit()

    # Alias BTCUSDT matches BTCUSD high-risk score -> 0.5x continuous dampener
    assert eng._devils_advocate_size_mult("BTCUSDT", "BUY") == pytest.approx(0.5)
    assert eng._devils_advocate_size_mult("EURUSD", "BUY") == pytest.approx(1.0)


def test_donchian_h1_breakout_crypto_only_and_dedups_per_h1_bar(monkeypatch):
    monkeypatch.setenv("DONCHIAN_H1_LIVE_ENABLED", "true")
    monkeypatch.setenv("DONCHIAN_H1_SYMBOLS", "BTCUSD,ETHUSD")
    eng = SignalCandidateEngine()

    buy_feats = {
        "last_close": 50000.0,
        "atr": 200.0,
        "stop_atr": 400.0,
        "h1_close": 50100.0,
        "h1_prev20_high": 49900.0,
        "h1_prev20_low": 48500.0,
        "h1_ema50": 49200.0,
        "h1_bar_ts": 1798500000,
    }
    # FX/gold excluded even with breakout features
    assert eng._evaluate_donchian_h1("EURUSD", buy_feats, "ctrader") is None
    assert eng._evaluate_donchian_h1("XAUUSD", buy_feats, "ctrader") is None

    # BTCUSD fires BUY once per H1 bar
    sig1 = eng._evaluate_donchian_h1("BTCUSD", buy_feats, "ctrader")
    assert sig1 is not None
    assert sig1["strategy"] == "DONCHIAN_H1_BREAKOUT"
    assert sig1["direction"] == "BUY"
    assert sig1["stop_loss"] == pytest.approx(49400.0)
    assert sig1["take_profit"] == pytest.approx(51400.0)
    # P0-1b: _donchian_h1_fired is recorded after geometry/timing checks pass
    eng._mark_donchian_h1_fired("BTCUSD", sig1["h1_bar_ts"])
    # Same H1 bar timestamp does not re-fire on next M5 scan
    assert eng._evaluate_donchian_h1("BTCUSDT", buy_feats, "ctrader") is None

    # Counter-EMA50 breakout is vetoed
    counter_feats = {**buy_feats, "h1_ema50": 51000.0, "h1_bar_ts": 1798503600}
    assert eng._evaluate_donchian_h1("BTCUSD", counter_feats, "ctrader") is None


def test_trend_d1_ctrend_variant_sits_in_cash_in_downtrend_and_long_in_uptrend():
    import pandas as pd
    from backend.services.trend_d1 import VARIANTS, ensemble_signal

    idx = pd.date_range("2025-01-01", periods=180, freq="D")
    up = pd.DataFrame({"close": [100.0 * (1.003 ** i) for i in range(180)]}, index=idx)
    down = pd.DataFrame({"close": [100.0 * (0.996 ** i) for i in range(180)]}, index=idx)
    sig_up = ensemble_signal(up, VARIANTS["CTREND"])
    sig_down = ensemble_signal(down, VARIANTS["CTREND"])
    assert float(sig_up.iloc[-1]) > 0.5
    assert float(sig_down.iloc[-1]) == 0.0


def test_max_protective_distance_allows_crypto_and_metal_targets_while_keeping_fx_cap():
    from backend.services.ctrader_service import CTraderService

    # FX stays at max(120 pips, 1.2%)
    assert CTraderService.max_protective_distance("EURUSD", 1.07) == pytest.approx(1.07 * 0.012)
    assert CTraderService.max_protective_distance("NZDJPY", 94.54) == pytest.approx(1.20)

    # Crypto (BTCUSD, ETHUSD) allows 6% so DONCHIAN_H1 3.5*ATR TP is not clipped to 1.2%
    assert CTraderService.max_protective_distance("BTCUSD", 48200.0) == pytest.approx(48200.0 * 0.06)
    assert CTraderService.max_protective_distance("ETHUSD", 1545.0) == pytest.approx(1545.0 * 0.06)
    # Metals (XAUUSD) allow 3%
    assert CTraderService.max_protective_distance("XAUUSD", 2620.0) == pytest.approx(2620.0 * 0.03)

    # Verify DONCHIAN_H1 geometry (SL 1.5*ATR, TP 3.5*ATR) passes validation unclipped
    for sym, px, atr in [("BTCUSD", 48200.0, 344.0), ("ETHUSD", 1545.0, 12.3)]:
        sl = round(px - 1.5 * atr, 2)
        tp = round(px + 3.5 * atr, 2)
        sl_c, tp_c = CTraderService.clamp_protective_prices(sym, px, sl, tp, "BUY")
        assert sl_c == pytest.approx(sl)
        assert tp_c == pytest.approx(tp)
        validated = CTraderService.validate_protective_geometry(sym, px, sl, tp, sl_c, tp_c, "BUY")
        assert validated == (sl_c, tp_c)


def test_fade_and_macro_live_overrides_respect_whitelist_and_defaults(monkeypatch):
    from backend.services.portfolio_risk_manager import is_shadow_strategy

    # Default off -> shadowed
    assert is_shadow_strategy("FADE_OVEREXTENSION", direction="BUY", symbol="BTCUSD") is True
    assert is_shadow_strategy("MACRO_EVENT_POST_REACTION", direction="BUY", symbol="EURUSD") is True

    # Enable FADE live on whitelist only
    monkeypatch.setenv("FADE_LIVE_ENABLED", "true")
    monkeypatch.setenv("FADE_LIVE_SYMBOLS", "BTCUSD,ETHUSD,EURUSD,XAUUSD")
    assert is_shadow_strategy("FADE_OVEREXTENSION", direction="SELL", symbol="BTCUSDT") is False
    assert is_shadow_strategy("FADE_OVEREXTENSION", direction="BUY", symbol="XAUUSD") is False
    assert is_shadow_strategy("FADE_OVEREXTENSION", direction="BUY", symbol="GBPUSD") is True

    # Enable MACRO_EVENT live
    monkeypatch.setenv("MACRO_EVENT_LIVE_ENABLED", "true")
    assert is_shadow_strategy("MACRO_EVENT_POST_REACTION", direction="BUY", symbol="EURUSD") is False




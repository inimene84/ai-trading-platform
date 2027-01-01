from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.database.models import Base, Trade
from backend.services.ctrader_service import CTraderService
from backend.services.ctrader_trade_sync import (
    is_simulated_ctrader_trade,
    reconcile_ctrader_positions,
)
from backend.services.portfolio_risk_manager import is_shadow_strategy
from backend.services.shadow_tracker import classify_gate
from backend.services.signal_candidate_engine import (
    CandidateStatus,
    SignalCandidateEngine,
)
from backend.strategies.mean_reversion import MeanReversionStrategy


def _mem_db():
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng)()


def test_reconcile_skips_simulated_rows():
    sim_row = SimpleNamespace(
        id=1,
        symbol="NZDUSD",
        broker="ctrader",
        broker_order_id="sim_ct_123456",
        broker_position_id=None,
        status="open",
        notes="cTrader order sim_ct_123456 placed (simulated)",
        entry_price=0.58793,
        exit_price=None,
        pnl=None,
        quantity=0.01,
        direction="BUY",
        closed_at=None,
    )
    assert is_simulated_ctrader_trade(sim_row) is True

    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [sim_row]
    broker = MagicMock()
    broker.get_recent_deal.return_value = {"execution_price": 0.58000, "gross_profit": -6.90}

    res = reconcile_ctrader_positions(db, live_positions=[], broker=broker)
    assert res["closed"] == 0
    assert sim_row.status == "open"
    assert sim_row.pnl is None
    broker.get_recent_deal.assert_not_called()


def test_get_recent_deal_never_cross_contaminates_different_position_id():
    svc = CTraderService()
    # Close deal for old position pos-100 on EURUSD
    svc.record_deal({
        "position_id": "pos-100",
        "symbol": "EURUSD",
        "execution_price": 1.0800,
        "gross_profit": -45.0,
        "close_type": "SL_TP",
    })
    # Entry fill for new position pos-200 must not overwrite EURUSD close deal,
    # and querying pos-200 must NOT return pos-100's deal!
    svc.record_deal({
        "position_id": "pos-200",
        "symbol": "EURUSD",
        "execution_price": 1.0850,
        "gross_profit": None,
        "closed_volume": None,
        "close_type": "CLOSED",
    })
    assert svc.get_recent_deal(position_id="pos-100")["gross_profit"] == -45.0
    assert svc.get_recent_deal(position_id="pos-200")["gross_profit"] is None
    assert svc.get_recent_deal(position_id="pos-300", symbol="EURUSD") is None
    assert svc.get_recent_deal(symbol="EURUSD")["position_id"] == "pos-100"


def test_reconcile_ignores_other_positions_close_deal_during_fill_grace():
    db = _mem_db()
    fresh = Trade(
        symbol="EURUSD",
        direction="BUY",
        quantity=0.05,
        entry_price=1.0900,
        status="open",
        broker="ctrader",
        exchange="ctrader",
        broker_position_id="pos-new-200",
        timestamp=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=5),
    )
    db.add(fresh)
    db.commit()

    other_pos = [{"symbol": "GBPUSD", "side": "BUY", "quantity": 0.05, "entry_price": 1.27, "position_id": "pos-gbp"}]
    broker = MagicMock()
    # Even if a caller/mock returned a close deal belonging to an older position on EURUSD:
    broker.get_recent_deal.return_value = {
        "position_id": "pos-old-100",
        "symbol": "EURUSD",
        "execution_price": 1.0800,
        "gross_profit": -99.0,
        "close_type": "SL_TP",
    }
    res = reconcile_ctrader_positions(db, live_positions=other_pos, broker=broker)
    db.refresh(fresh)
    assert res["closed"] == 0
    assert fresh.status == "open"
    assert fresh.exit_price is None
    assert fresh.pnl != -99.0


def test_fade_geometry_vetoes_poor_rr_and_caps_sl():
    engine = SignalCandidateEngine()

    poor = {
        "last_close": 1.1000,
        "atr": 0.0010,
        "stop_atr": 0.0010,
        "rsi": 20.0,
        "ema_slow": 1.1005,
        "recent_low": 1.0995,
        "recent_high": 1.1020,
        "h1_trend": "BULLISH",
    }
    assert engine._evaluate_fade("EURUSD", poor, "ctrader") is None

    good = {
        "last_close": 1.1000,
        "atr": 0.0010,
        "stop_atr": 0.0010,
        "rsi": 20.0,
        "ema_slow": 1.1040,
        "recent_low": 1.0900,
        "recent_high": 1.1050,
        "h1_trend": "BULLISH",
    }
    sig = engine._evaluate_fade("EURUSD", good, "ctrader")
    assert sig is not None
    assert sig["stop_loss"] == 1.09800
    assert sig["take_profit"] == 1.10400


def test_fade_and_slingshot_demoted_to_shadow_and_classified():
    assert is_shadow_strategy("SLINGSHOT_PULLBACK_REENTRY") is True
    assert is_shadow_strategy("FADE_OVEREXTENSION") is True
    assert is_shadow_strategy("STRADDLE_VOLATILITY_BRACKET") is True
    assert classify_gate("shadow_strategy (FADE_OVEREXTENSION) | Extreme RSI", "rejected") == "shadow_strategy"


@pytest.mark.asyncio
async def test_shadow_fade_does_not_block_live_strategy_or_execute_when_forced(monkeypatch):
    monkeypatch.setenv("CTRADER_INVERT_SIDE", "false")
    monkeypatch.setenv("MACRO_EVENT_LIVE_ENABLED", "true")
    engine = SignalCandidateEngine()
    bars = [{"close": 1.10 + i * 0.0002, "high": 1.102, "low": 1.098, "volume": 100} for i in range(25)]
    fade_sig = {
        "strategy": "FADE_OVEREXTENSION",
        "direction": "BUY",
        "entry_price": 1.1000,
        "stop_loss": 1.0980,
        "take_profit": 1.1040,
        "timing_mode": "POST_REACTION",
        "confidence": 0.78,
        "reason": "fade test",
    }
    macro_sig = {
        "strategy": "MACRO_EVENT_POST_REACTION",
        "direction": "BUY",
        "entry_price": 1.1000,
        "stop_loss": 1.0980,
        "take_profit": 1.1040,
        "timing_mode": "POST_REACTION",
        "confidence": 0.75,
        "reason": "macro test",
    }
    with patch("backend.services.signal_candidate_engine.ctrader_service.get_trendbars", return_value=bars), \
         patch.object(engine, "_attach_stop_atr", new_callable=AsyncMock), \
         patch.object(engine, "_evaluate_momentum", return_value=None), \
         patch.object(engine, "_evaluate_fade", return_value=dict(fade_sig)), \
         patch.object(engine, "_evaluate_straddle", return_value=dict(macro_sig)), \
         patch.object(engine, "_evaluate_slingshot", return_value=None), \
         patch.object(engine, "_fx_gate_mode", return_value="off"), \
         patch.object(engine, "_has_open_position", return_value=False), \
         patch.object(engine, "_portfolio_risk_breach", return_value=None), \
         patch.object(engine, "_record_shadow_signal") as shadow_spy, \
         patch("backend.services.signal_candidate_engine.is_venue_open", return_value=True):
        generated = await engine.scan_markets(universe=["EURUSD"], timeframe="M5")

    shadow_spy.assert_called_once()
    assert len(generated) == 1
    assert generated[0]["strategy"] == "MACRO_EVENT_POST_REACTION"

    # Even if a shadow candidate is injected directly and forced, execute refuses and cancels it
    engine.candidates["sh-1"] = {
        "id": "sh-1",
        "symbol": "EURUSD",
        "broker": "ctrader",
        "strategy": "SLINGSHOT_PULLBACK_REENTRY",
        "direction": "BUY",
        "entry_price": 1.10,
        "stop_loss": 1.098,
        "take_profit": 1.105,
        "status": CandidateStatus.READY,
        "earliest_exec_at": 0,
        "latest_exec_at": 9999999999,
        "sizing": {"lots": 0.01, "risk_usd": 2.0},
    }
    res = await engine.execute_candidate("sh-1", force=True)
    assert res["success"] is False
    assert engine.candidates["sh-1"]["status"] == CandidateStatus.CANCELLED


def test_straddle_uses_market_price_and_respects_bearish_trend():
    engine = SignalCandidateEngine()
    bearish_feat = {
        "last_close": 1.1000,
        "atr": 0.0020,
        "stop_atr": 0.0020,
        "rsi": 50.0,
        "trend": "BEARISH",
        "h1_trend": "BEARISH",
        "volatility_pct": 0.10,
        "recent_high": 1.1150,
        "recent_low": 1.0950,
    }
    sig = engine._evaluate_straddle("EURUSD", bearish_feat, "ctrader")
    assert sig is not None
    assert sig["direction"] == "SELL"
    assert sig["entry_price"] == 1.1000
    assert sig["stop_loss"] == 1.10200
    assert sig["take_profit"] == 1.09600


def test_mean_reversion_neutral_has_no_stops():
    strat = MeanReversionStrategy()
    bars = [
        {"close": 100.0 + (0.4 if i % 2 == 0 else -0.4), "high": 100.6, "low": 99.4, "volume": 100}
        for i in range(40)
    ]
    sig = strat.generate_signal("BTCUSDT", bars)
    assert sig.signal == "NEUTRAL"
    assert sig.stop_loss is None
    assert sig.take_profit is None

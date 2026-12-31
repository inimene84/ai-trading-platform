"""Regression tests for Dec 20 cross-venue flatten (12207->12208),
cross-venue partial-TP / trailing-stop contamination (12199, 12092...),
and STRADDLE SELL shadow gating (435385b drawdown).
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database.models import Base, Trade
from backend.services.signal_candidate_engine import (
    CandidateStatus,
    SignalCandidateEngine,
)
from backend.services.trading_loop import TradingLoopService
from backend.services.trading_loop_helpers import (
    PartialTPManager,
    TrailingStopManager,
    is_ctrader_trade,
    trades_for_direction_cap,
)


def _mem_session():
    eng = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng)


def _ctrader_btc_row(**over):
    defaults = dict(
        symbol="BTCUSDT",
        direction="SELL",
        quantity=0.04,
        entry_price=46433.32,
        stop_loss=46734.721,
        take_profit=45876.557,
        status="open",
        strategy="STRADDLE_VOLATILITY_BRACKET",
        broker="ctrader",
        exchange="ctrader",
        broker_position_id="311923029",
        mode="demo",
        notes="cTrader order 336483900 placed (sent)",
    )
    defaults.update(over)
    return Trade(**defaults)


def _risk_cfg():
    return SimpleNamespace(
        partial_tp_enabled=True,
        partial_tp_atr_mult=0.5,
        partial_tp_close_pct=0.5,
        trailing_stop_enabled=True,
        native_trailing_enabled=False,
        trail_activation_atr=0.5,
        trail_atr_mult=0.5,
        step_trail_enabled=False,
        roundtrip_cost_rate=0.001,
    )


def _bars(start=46400.0, end=45000.0, n=20):
    step = (end - start) / (n - 1)
    return [
        {"open": start + i * step, "high": start + i * step + 50, "low": start + i * step - 50, "close": start + i * step}
        for i in range(n)
    ]


def test_is_ctrader_trade_and_direction_cap_include_ctrader_subbrokers():
    ct_demo = SimpleNamespace(symbol="BTCUSDT", broker="ctrader", exchange="ctrader", broker_position_id="123")
    ct_paper = SimpleNamespace(symbol="EURUSD", broker="ctrader:paper", exchange="ctrader", broker_position_id=None)
    bn = SimpleNamespace(symbol="BTCUSDC", broker="binance_futures", exchange="binance_futures", broker_position_id="BTCUSDC:LONG")

    assert is_ctrader_trade(ct_demo) is True
    assert is_ctrader_trade(ct_paper) is True
    assert is_ctrader_trade(bn) is False
    assert trades_for_direction_cap([ct_demo, ct_paper, bn], "binance_futures") == [bn]
    assert trades_for_direction_cap([ct_demo, ct_paper, bn], "ctrader") == [ct_demo, ct_paper]


def test_partial_tp_and_trailing_stop_never_touch_ctrader_crypto_rows():
    Session = _mem_session()
    with Session() as db:
        row = _ctrader_btc_row()
        db.add(row)
        db.commit()
        orig_qty = row.quantity
        orig_sl = row.stop_loss
        orig_notes = row.notes

        ut_mock = MagicMock()
        with patch("backend.services.trading_loop_helpers.UnifiedTrading", return_value=ut_mock):
            PartialTPManager.apply_partial_tp(db, "BTCUSDT", _bars(), _risk_cfg(), "combined")
            PartialTPManager.apply_partial_tp_live(db, "BTCUSDT", _bars(), _risk_cfg(), MagicMock())
            TrailingStopManager.apply_trailing_stop(db, "BTCUSDT", _bars(), {}, _risk_cfg(), MagicMock())

        db.refresh(row)
        ut_mock.place_order.assert_not_called()
        assert row.quantity == orig_qty
        assert row.stop_loss == orig_sl
        assert row.notes == orig_notes
        assert "PARTIAL_TP_DONE" not in (row.notes or "")


@pytest.mark.asyncio
async def test_binance_loop_does_not_flatten_ctrader_btcusdt_when_processing_btcusdc(monkeypatch):
    Session = _mem_session()
    with Session() as db:
        ct_row = _ctrader_btc_row(symbol="BTCUSDT", direction="SELL", broker_position_id="311923029")
        db.add(ct_row)
        db.commit()
        ct_id = ct_row.id

    loop = TradingLoopService.__new__(TradingLoopService)
    loop._symbols = ["BTCUSDC"]
    loop._cycle_positions = []
    loop._sl_cooldown = {}
    loop._entries_blocked = False
    loop._cycle_balance = {}
    loop._cycle_equity = 1000.0
    loop._cycle_available = 1000.0
    loop._strategy_name = "combined"
    loop._pyramid_mode = False
    loop._pyramid_layers = {}
    loop._open_count = 0
    loop._total_open_count = 0
    loop._high_water = {}
    loop._crypto_broker_name = lambda: "binance_futures"
    loop._sizing_equity = lambda *a, **k: 1000.0
    loop._regime_detector_for = lambda s: None
    loop._is_market_open = lambda s: True
    loop._should_evaluate_bar = lambda s, b: True
    loop._fetch_bars = AsyncMock(return_value=_bars(46000, 46800, 60))
    loop._check_sl_tp = MagicMock()
    loop.risk_config = SimpleNamespace(symbol_blacklist=set(), opinion_close_cooldown_min=30)

    seen_existing = {}

    class FakeDecisionEngine:
        def __init__(self, *a, **k):
            pass

        async def evaluate_symbol(self, symbol, bars, existing_position=None, **k):
            seen_existing["value"] = existing_position
            return None

        async def evaluate(self, symbol, bars, existing_position=None, **k):
            seen_existing["value"] = existing_position
            return None

    with patch("backend.database.connection.SessionLocal", Session), \
         patch("backend.services.trading_loop.DecisionEngine", FakeDecisionEngine):
        await loop._process_symbol_inner("BTCUSDC", 0.5, 0.5, 4)

    # cTrader row must NOT be passed to Binance's DecisionEngine as existing_position
    assert seen_existing.get("value") is None
    with Session() as db:
        refreshed = db.get(Trade, ct_id)
        assert refreshed.status == "open"
        assert "OPPOSING FLATTEN" not in (refreshed.notes or "")


@pytest.mark.asyncio
async def test_straddle_buy_and_sell_are_both_shadow_only(monkeypatch):
    monkeypatch.setenv("STRADDLE_ALLOW_SELL", "true")
    monkeypatch.setenv("CTRADER_INVERT_SIDE", "false")
    monkeypatch.setenv("CTRADER_SYMBOL_BLOCKLIST", "none")

    eng = SignalCandidateEngine()
    bars = [{"close": 1.10, "high": 1.102, "low": 1.098, "volume": 100}] * 25
    sell_sig = {
        "strategy": "STRADDLE_VOLATILITY_BRACKET",
        "direction": "SELL",
        "entry_price": 1.1000,
        "stop_loss": 1.1020,
        "take_profit": 1.0960,
        "timing_mode": "PRE_EVENT",
        "confidence": 0.75,
        "reason": "bearish straddle",
    }
    buy_sig = dict(sell_sig, direction="BUY", stop_loss=1.0980, take_profit=1.1040, reason="bullish straddle")

    with patch("backend.services.signal_candidate_engine.ctrader_service.get_trendbars", return_value=bars), \
         patch.object(eng, "_attach_stop_atr", new_callable=AsyncMock), \
         patch.object(eng, "_evaluate_momentum", return_value=None), \
         patch.object(eng, "_evaluate_fade", return_value=None), \
         patch.object(eng, "_evaluate_slingshot", return_value=None), \
         patch.object(eng, "_fx_gate_mode", return_value="off"), \
         patch.object(eng, "_has_open_position", return_value=False), \
         patch.object(eng, "_portfolio_risk_breach", return_value=None), \
         patch.object(eng, "_record_shadow_signal") as shadow_spy, \
         patch("backend.services.signal_candidate_engine.is_venue_open", return_value=True):
        with patch.object(eng, "_evaluate_straddle", return_value=dict(sell_sig)):
            out_sell = await eng.scan_markets(universe=["EURUSD"], timeframe="M5")
        assert out_sell == []

        with patch.object(eng, "_evaluate_straddle", return_value=dict(buy_sig)):
            out_buy = await eng.scan_markets(universe=["EURUSD"], timeframe="M5")
        assert out_buy == []
        assert shadow_spy.call_count == 2

    # Direct execute(force=True) on STRADDLE SELL and BUY candidates is refused and cancelled
    for cid, direction, sl, tp in [
        ("str-sell-1", "SELL", 1.102, 1.096),
        ("str-buy-1", "BUY", 1.098, 1.104),
    ]:
        eng.candidates[cid] = {
            "id": cid,
            "symbol": "EURUSD",
            "broker": "ctrader",
            "strategy": "STRADDLE_VOLATILITY_BRACKET",
            "direction": direction,
            "entry_price": 1.10,
            "stop_loss": sl,
            "take_profit": tp,
            "status": CandidateStatus.READY,
            "earliest_exec_at": 0,
            "latest_exec_at": 9999999999,
            "sizing": {"lots": 0.01, "risk_usd": 2.0},
        }
        res = await eng.execute_candidate(cid, force=True)
        assert res["success"] is False
        assert eng.candidates[cid]["status"] == CandidateStatus.CANCELLED

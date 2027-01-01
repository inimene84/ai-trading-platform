"""Unit tests for QuantumTrade review fixes (2026-12-31)."""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def test_ctrader_alias_duplicate_guard_blocks_btcusdt_when_btcusd_open():
    from backend.services.signal_candidate_engine import SignalCandidateEngine

    eng = SignalCandidateEngine()
    eng.execution_config["one_position_per_symbol"] = True
    with patch.object(eng, "_open_position_keys", return_value={("BTCUSD", "BUY")}):
        assert eng._has_open_position("ctrader", "BTCUSDT", "BUY") is True
        assert eng._has_open_position("ctrader", "BTCUSD", "BUY") is True
        assert eng._has_open_position("ctrader", "BTCUSDT", "SELL") is False


def test_paper_reduce_only_never_opens_phantom_opposite_leg():
    from backend.services.unified_trading import PaperTradingEngine, UnifiedOrder, OrderSide, OrderType

    engine = PaperTradingEngine()
    pid = engine.create_portfolio(name="test_reduce", balance=10000.0, leverage=10.0)
    # Send reduce_only SELL when no LONG position exists -> must NOT open a SHORT phantom leg
    res = engine.place_order(
        pid,
        UnifiedOrder(
            symbol="SOLUSDC",
            side=OrderSide.SELL,
            order_type=OrderType.MARKET,
            quantity=0.5,
            price=60.0,
            reduce_only=True,
        ),
    )
    assert res.success is True
    pf = engine.get_portfolio(pid)
    pos = pf["positions"].get("SOLUSDC", {})
    assert pos.get("long", 0) == 0
    assert pos.get("short", 0) == 0

    # Open LONG 1.0, then send reduce_only SELL 1.5 -> closes LONG to 0 and does NOT flip to SHORT 0.5
    engine.place_order(
        pid,
        UnifiedOrder(
            symbol="BTCUSDC",
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            quantity=1.0,
            price=50000.0,
            reduce_only=False,
        ),
    )
    engine.place_order(
        pid,
        UnifiedOrder(
            symbol="BTCUSDC",
            side=OrderSide.SELL,
            order_type=OrderType.MARKET,
            quantity=1.5,
            price=49000.0,
            reduce_only=True,
        ),
    )
    pf = engine.get_portfolio(pid)
    pos = pf["positions"].get("BTCUSDC", {})
    assert pos.get("long", 0) == 0
    assert pos.get("short", 0) == 0


def test_macro_event_post_reaction_is_shadow_only():
    from backend.services.portfolio_risk_manager import is_shadow_strategy

    assert is_shadow_strategy("MACRO_EVENT_POST_REACTION") is True
    assert is_shadow_strategy("macro_event_post_reaction") is True


def test_combined_htf_trend_gate_blocks_buy_in_downtrend(monkeypatch):
    monkeypatch.setenv("COMBINED_HTF_TREND_GATE_ENABLED", "true")
    from backend.services.trading_loop import TradingLoopService

    svc = TradingLoopService()
    # Synthetic downtrend: 600 H1 bars falling from 100 to 60
    bars_h1 = [{"close": 100.0 - i * 0.06, "high": 101.0 - i * 0.06, "low": 99.0 - i * 0.06} for i in range(600)]
    bars_d1 = [{"close": 120.0 - i * 0.25} for i in range(250)]

    async def fake_klines(sym, interval="1h", limit=600):
        return bars_h1 if interval == "1h" else bars_d1

    with patch("backend.services.binance_market_data.binance_market_data.get_klines", side_effect=fake_klines):
        veto_buy = asyncio.run(svc._evaluate_combined_htf_trend_gate("SOLUSDC", "BUY"))
        veto_sell = asyncio.run(svc._evaluate_combined_htf_trend_gate("SOLUSDC", "SELL"))

    assert veto_buy is not None and "BUY blocked" in veto_buy
    assert veto_sell is None


def test_ctrader_sync_skips_error_when_not_yet_reconciled():
    from backend.services.ctrader_trade_sync import reconcile_ctrader_positions
    from backend.database.models import Trade

    fake_row = MagicMock(spec=Trade)
    fake_row.id = 999
    fake_row.symbol = "ETHUSD"
    fake_row.direction = "SELL"
    fake_row.broker = "ctrader"
    fake_row.status = "open"
    fake_row.broker_position_id = "314786245"
    fake_row.mode = "demo"

    fake_db = MagicMock()
    fake_db.query.return_value.filter.return_value.all.return_value = [fake_row]

    fake_broker = MagicMock()
    fake_broker.positions_reconciled = False
    fake_broker.get_recent_deal.return_value = None

    with patch("backend.services.ctrader_trade_sync.logger") as mock_log:
        res = reconcile_ctrader_positions(fake_db, live_positions=[], broker=fake_broker)
        assert res["closed"] == 0
        mock_log.error.assert_not_called()
        mock_log.info.assert_called()


def test_htf_fetch_falls_back_to_ctrader_trendbars_for_gold():
    from backend.services.signal_candidate_engine import SignalCandidateEngine

    eng = SignalCandidateEngine()
    fake_ct_bars = [{"date": f"2026-12-{i}", "open": 2600.0, "high": 2605.0, "low": 2595.0, "close": 2602.0, "volume": 10.0} for i in range(520)]

    with patch("backend.services.market_data_fallback.history_with_source", return_value=(None, "none")), \
         patch("backend.services.signal_candidate_engine.ctrader_service.get_trendbars", return_value=fake_ct_bars):
        bars = asyncio.run(eng._fetch_htf_h1_bars("XAUUSD", "ctrader", []))
        assert len(bars) == 520

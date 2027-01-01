"""Regression tests for Dec 28 profitability & accounting fixes:
1. Alias cooldown sharing (BTCUSDT <-> BTCUSD, ETHUSDT <-> ETHUSD).
2. Binance paper PARTIAL_TP_DONE preserves partial_pnl in trade.pnl on SL/TP and OPPOSING FLATTEN.
3. cTrader close deal parsing and sync records net P&L (gross + swap + commission + conversion fee).
4. EURAUD blocked when in CTRADER_SYMBOL_BLOCKLIST.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database.models import Base, Trade
from backend.services.ctrader_service import parse_close_position_financials
from backend.services.ctrader_trade_sync import reconcile_ctrader_positions
from backend.services.entry_blocklists import entry_block_reason
from backend.services.signal_candidate_engine import SignalCandidateEngine
from backend.services.trading_loop import TradingLoopService
from backend.services.trading_loop_helpers import (
    PartialTPManager,
    get_recorded_partial_pnl,
)
from backend.services.unified_trading import UnifiedOrderResponse


def _mem_session():
    eng = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng)


def test_alias_cooldown_blocks_btcusd_and_ethusd():
    eng = SignalCandidateEngine()
    eng.set_symbol_cooldown("BTCUSDT", duration_sec=600)
    assert eng.is_symbol_cooling_down("BTCUSDT") is True
    assert eng.is_symbol_cooling_down("BTCUSD") is True
    assert eng.is_symbol_cooling_down("BTCUSDC") is True
    assert eng.is_symbol_cooling_down("ETHUSD") is False

    eng.set_symbol_cooldown("ETHUSD", duration_sec=600)
    assert eng.is_symbol_cooling_down("ETHUSDT") is True
    assert eng.is_symbol_cooling_down("EURUSD") is False


def test_euraud_blocked_when_in_blocklist(monkeypatch):
    monkeypatch.setenv("CTRADER_SYMBOL_BLOCKLIST", "GBPUSD,EURAUD")
    assert entry_block_reason("ctrader", "EURAUD") is not None


def test_partial_tp_metadata_preserved_on_paper_sl_close():
    Session = _mem_session()
    with Session() as db:
        trade = Trade(
            symbol="LINKUSDC",
            direction="BUY",
            quantity=20.0,
            entry_price=10.0,
            stop_loss=9.5,
            take_profit=12.0,
            status="open",
            broker="binance_futures",
            exchange="binance_futures",
            mode="paper",
            notes="entry",
        )
        db.add(trade)
        db.commit()
        tid = trade.id

        bars = [{"open": 10.0, "high": 10.2, "low": 9.8, "close": 10.0}] * 19 + [
            {"open": 10.4, "high": 10.6, "low": 10.3, "close": 10.5}
        ]
        risk_cfg = SimpleNamespace(
            partial_tp_enabled=True,
            partial_tp_atr_mult=1.0,
            partial_tp_close_pct=0.5,
            taker_fee_rate=0.0004,
            slippage_rate=0.0002,
        )
        partial_resp = UnifiedOrderResponse(
            success=True,
            order_id="ptp-1",
            message="ok",
            mode="paper",
            filled_price=10.5,
            commission=0.02,
            realized_pnl=None,
        )
        with patch("backend.services.trading_loop_helpers.UnifiedTrading") as ut_cls:
            ut_cls.return_value.place_order.return_value = partial_resp
            PartialTPManager.apply_partial_tp(db, "LINKUSDC", bars, risk_cfg, "combined")
        db.commit()

        db.refresh(trade)
        assert trade.quantity == pytest.approx(10.0)
        # (10.5 - 10.0) * 10 - 0.02 = 4.98
        assert trade.broker_metadata["partial_realized_pnl"] == pytest.approx(4.98)
        assert get_recorded_partial_pnl(trade) == pytest.approx(4.98)

        # Now hit ratcheted BE+fees stop around 10.012 on the remaining 10 units
        loop = TradingLoopService.__new__(TradingLoopService)
        loop._binance_order_session_id = lambda: "paper-test"
        loop._ensure_exchange_protection = MagicMock()
        loop._apply_trailing_stop = MagicMock()
        loop._apply_partial_tp = MagicMock()
        loop._is_live_binance = lambda: False
        loop._high_water = {}
        loop._sl_cooldown = {}
        loop._pyramid_mode = False
        loop.risk_config = risk_cfg
        close_resp = UnifiedOrderResponse(
            success=True,
            order_id="sl-1",
            message="ok",
            mode="paper",
            filled_price=10.01,
            commission=0.01,
            realized_pnl=None,
        )
        with patch("backend.services.trading_loop.UnifiedTrading") as ut_cls:
            ut_cls.return_value.place_order.return_value = close_resp
            loop._check_sl_tp(db, "LINKUSDC", [{"open": 10.05, "high": 10.06, "low": 9.99, "close": 10.00}])

        closed = db.get(Trade, tid)
        assert closed.status == "closed"
        # Remaining leg: (10.01 - 10.0) * 10 - 0.01 = 0.09; plus prior 4.98 = 5.07
        assert closed.pnl == pytest.approx(5.07)
        assert "incl partial_pnl=$+4.9800" in (closed.notes or "")


def test_partial_pnl_notes_fallback_skips_live_pyramid_notes():
    legacy_paper = SimpleNamespace(
        broker_metadata=None,
        notes="entry | PARTIAL_TP_DONE: closed 50% (10.932546) @ 9.224000, partial PnL=$+0.8418",
    )
    assert get_recorded_partial_pnl(legacy_paper) == pytest.approx(0.8418)

    live_row = SimpleNamespace(
        broker_metadata=None,
        notes="entry | PARTIAL_TP_DONE: live closed 50% (1.0) @ 100.0, partial PnL=$+5.0000",
    )
    assert get_recorded_partial_pnl(live_row) == 0.0


@pytest.mark.asyncio
async def test_opposing_flatten_preserves_prior_partial_pnl():
    Session = _mem_session()
    with Session() as db:
        existing = Trade(
            symbol="BTCUSDC",
            direction="BUY",
            quantity=1.0,
            entry_price=100.0,
            stop_loss=98.0,
            take_profit=110.0,
            status="open",
            broker="binance_futures",
            exchange="binance_futures",
            mode="paper",
            broker_metadata={"partial_realized_pnl": 3.5},
            notes="entry | PARTIAL_TP_DONE: closed 50% (1.0) @ 103.5, partial PnL=$+3.5000",
        )
        db.add(existing)
        db.commit()
        tid = existing.id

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
    loop._open_count = 1
    loop._total_open_count = 1
    loop._high_water = {}
    loop._execution_lock = asyncio.Lock()
    loop._crypto_broker_name = lambda: "binance_futures"
    loop._binance_order_session_id = lambda: "paper-test"
    loop._sizing_equity = lambda *a, **k: 1000.0
    loop._regime_detector_for = lambda s: None
    loop._is_market_open = lambda s: True
    loop._should_evaluate_bar = lambda s, b: True
    loop._fetch_bars = AsyncMock(return_value=[
        {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5}
    ] * 60)
    loop._check_sl_tp = MagicMock()
    loop.risk_config = SimpleNamespace(
        symbol_blacklist=set(),
        opinion_close_cooldown_min=30,
        min_hold_bars=0,
        max_positions=10,
    )

    decision = SimpleNamespace(
        action="CLOSE_LONG",
        symbol="BTCUSDC",
        quantity=1.0,
        entry_price=99.0,
        stop_loss=None,
        take_profit=None,
        is_pyramid=False,
        confidence=0.9,
        reason="opposing flip",
        strategy="combined",
        regime=None,
        metadata={},
    )
    close_resp = UnifiedOrderResponse(
        success=True,
        order_id="flat-1",
        message="ok",
        mode="paper",
        filled_price=99.0,
        commission=0.0,
        realized_pnl=-1.0,
    )

    class FakeDecisionEngine:
        def __init__(self, *a, **k):
            pass

        async def evaluate_symbol(self, *a, **k):
            return decision

        async def evaluate(self, *a, **k):
            return decision

    with patch("backend.database.connection.SessionLocal", Session), \
         patch("backend.services.trading_loop.DecisionEngine", FakeDecisionEngine), \
         patch("backend.services.trading_loop.UnifiedTrading") as ut_cls, \
         patch("backend.services.trading_loop.influx._write", new_callable=AsyncMock), \
         patch("backend.services.trading_loop.TradingLoopService._binance_order_session_id", return_value="paper-test"):
        ut_cls.return_value.place_order.return_value = close_resp
        await loop._process_symbol_inner("BTCUSDC", 0.5, 0.5, 4)

    with Session() as db:
        row = db.get(Trade, tid)
        assert row.status == "closed"
        # Remaining -1.0 + prior 3.5 = +2.5
        assert row.pnl == pytest.approx(2.5)
        assert "incl partial_pnl=$+3.5000" in (row.notes or "")


def test_parse_close_position_financials_and_sync_net_pnl():
    deal = SimpleNamespace(moneyDigits=2)
    close_detail = SimpleNamespace(
        moneyDigits=2,
        grossProfit=1000,      # +10.00
        swap=-125,             # -1.25
        commission=-45,        # -0.45
        pnlConversionFee=-10,  # -0.10
    )
    fin = parse_close_position_financials(deal, close_detail)
    assert fin == {
        "gross_profit": 10.0,
        "swap": -1.25,
        "commission": -0.45,
        "pnl_conversion_fee": -0.10,
        "net_profit": 8.2,
    }

    Session = _mem_session()
    with Session() as db:
        row = Trade(
            symbol="EURUSD",
            direction="BUY",
            quantity=0.10,
            entry_price=1.0800,
            status="open",
            broker="ctrader",
            exchange="ctrader",
            broker_position_id="pos-net-1",
            timestamp=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1),
        )
        db.add(row)
        db.commit()

        broker = MagicMock()
        broker.get_positions.return_value = []
        broker.get_recent_deal.return_value = {
            "position_id": "pos-net-1",
            "symbol": "EURUSD",
            "execution_price": 1.0810,
            "close_type": "SL_TP",
            **fin,
        }
        reconcile_ctrader_positions(db, live_positions=[], broker=broker)
        db.refresh(row)
        assert row.status == "closed"
        assert row.pnl == pytest.approx(8.2)
        assert row.broker_metadata["close_deal"]["commission"] == pytest.approx(-0.45)
        assert row.broker_metadata["close_deal"]["swap"] == pytest.approx(-1.25)

    # Fallback when only gross_profit + commission/swap exist (no net_profit key)
    with Session() as db:
        row2 = Trade(
            symbol="EURUSD",
            direction="SELL",
            quantity=0.10,
            entry_price=1.0800,
            status="open",
            broker="ctrader",
            exchange="ctrader",
            broker_position_id="pos-net-2",
            timestamp=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1),
        )
        db.add(row2)
        db.commit()
        broker2 = MagicMock()
        broker2.get_positions.return_value = []
        broker2.get_recent_deal.return_value = {
            "position_id": "pos-net-2",
            "symbol": "EURUSD",
            "execution_price": 1.0790,
            "gross_profit": -5.0,
            "commission": -0.42,
            "swap": -0.08,
            "close_type": "SL_TP",
        }
        reconcile_ctrader_positions(db, live_positions=[], broker=broker2)
        db.refresh(row2)
        assert row2.pnl == pytest.approx(-5.5)


@pytest.mark.asyncio
async def test_macro_event_skips_mock_stale_future_and_counter_h1(monkeypatch):
    monkeypatch.setenv("MACRO_EVENT_LIVE_ENABLED", "true")
    import time as _time

    monkeypatch.setenv("CTRADER_SYMBOL_BLOCKLIST", "none")
    monkeypatch.setenv("CTRADER_INVERT_SIDE", "false")
    monkeypatch.setenv("CTRADER_MIN_STOP_PIPS", "10")

    eng = SignalCandidateEngine()
    now_ts = int(_time.time())
    bullish_bars = [
        {
            "open": 1.0800 + i * 0.0005,
            "close": 1.0803 + i * 0.0005,
            "high": 1.0805 + i * 0.0005,
            "low": 1.0799 + i * 0.0005,
            "volume": 100,
        }
        for i in range(30)
    ]

    # 1. Mock fallback calendar must never generate trades
    mock_cal = {
        "is_mock": True,
        "events": [{"event": "NFP", "currency": "USD", "impact": "high", "is_mock": True}],
    }
    with patch("backend.services.sentry_state.is_trading_allowed", return_value=True), \
         patch("backend.routes.news.get_economic_calendar", new=AsyncMock(return_value=mock_cal)), \
         patch("backend.routes.news.get_news_feed", new=AsyncMock(return_value={})), \
         patch("backend.routes.news.get_market_sentiment", new=AsyncMock(return_value={})):
        assert await eng.scan_news_and_events() == []

    # 2. Stale Monday events at top of list must be skipped while live event #5 arms!
    live_cal = {
        "is_mock": False,
        "events": [
            {"event": "Old1", "currency": "USD", "impact": "high", "event_ts": now_ts - 86400},
            {"event": "Old2", "currency": "USD", "impact": "high", "event_ts": now_ts - 7200},
            {"event": "Old3", "currency": "USD", "impact": "high", "event_ts": now_ts - 3600},
            {"event": "Future", "currency": "USD", "impact": "high", "event_ts": now_ts + 7200},
            {"event": "LiveCPI", "currency": "USD", "impact": "high", "event_ts": now_ts - 300},
        ],
    }
    async def attach_bull_h1(_sym, _broker, feats):
        feats["stop_atr"] = 0.0020
        feats["h1_trend"] = "BULLISH"

    async def attach_bear_h1(_sym, _broker, feats):
        feats["stop_atr"] = 0.0020
        feats["h1_trend"] = "BEARISH"

    with patch("backend.services.sentry_state.is_trading_allowed", return_value=True), \
         patch("backend.services.signal_candidate_engine.ctrader_service.get_trendbars", return_value=bullish_bars), \
         patch("backend.routes.news.get_economic_calendar", new=AsyncMock(return_value=live_cal)), \
         patch("backend.routes.news.get_news_feed", new=AsyncMock(return_value={})), \
         patch("backend.routes.news.get_market_sentiment", new=AsyncMock(return_value={})), \
         patch.object(eng, "_has_open_position", return_value=False), \
         patch.object(eng, "_portfolio_risk_breach", return_value=None):
        # Counter-H1 (M5 BULLISH vs H1 BEARISH) -> vetoed
        with patch.object(eng, "_attach_stop_atr", side_effect=attach_bear_h1):
            assert await eng.scan_news_and_events() == []
        # Aligned H1 BULLISH -> LiveCPI (5m post-release) arms cleanly
        with patch.object(eng, "_attach_stop_atr", side_effect=attach_bull_h1):
            created = await eng.scan_news_and_events()
            assert len(created) == 1
            assert "LiveCPI" in created[0]["reason"]
            assert created[0]["direction"] == "BUY"


def test_slingshot_requires_h1_alignment_and_closed_rejection_candle():
    eng = SignalCandidateEngine()
    base_buy = {
        "last_close": 50000.0,
        "atr": 400.0,
        "stop_atr": 400.0,
        "rsi": 35.0,
        "trend": "BULLISH",
        "h1_trend": "BULLISH",
        "recent_low": 49700.0,
        "recent_high": 50800.0,
        "bullish_rejection": True,
        "bearish_rejection": False,
    }
    # Counter-H1 BUY vetoed
    assert eng._evaluate_slingshot("BTCUSD", {**base_buy, "h1_trend": "BEARISH"}, "ctrader") is None
    # Falling-knife non-rejection candle vetoed
    assert eng._evaluate_slingshot("BTCUSD", {**base_buy, "bullish_rejection": False}, "ctrader") is None
    # Aligned + rejection passes
    sig = eng._evaluate_slingshot("BTCUSD", base_buy, "ctrader")
    assert sig is not None and sig["direction"] == "BUY"

    base_sell = {
        **base_buy,
        "rsi": 64.0,
        "trend": "BEARISH",
        "h1_trend": "NEUTRAL",
        "bullish_rejection": False,
        "bearish_rejection": True,
    }
    # SELL requires explicit H1 BEARISH when h1_trend is present
    assert eng._evaluate_slingshot("BTCUSD", base_sell, "ctrader") is None
    sig_s = eng._evaluate_slingshot("BTCUSD", {**base_sell, "h1_trend": "BEARISH"}, "ctrader")
    assert sig_s is not None and sig_s["direction"] == "SELL"


@pytest.mark.asyncio
async def test_opposing_flatten_disabled_by_default():
    from backend.services.decision_engine import DecisionEngine
    from backend.services.risk_config import RiskConfig
    from backend.strategies.base import StrategySignal

    cfg = RiskConfig(_env_file=None)
    assert cfg.opposing_flatten_enabled is False
    assert cfg.partial_tp_atr_mult == pytest.approx(1.4)

    de = DecisionEngine(cfg)
    de.enable_kronos = False
    de.enable_jesse_ml = False
    de.config.enable_personas = False
    de.config.use_risk_reviewer_llm = False
    bars = [{"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 100}] * 60
    existing = SimpleNamespace(direction="BUY", quantity=0.5, symbol="BTCUSDC", entry_price=100.0)
    de.strategy.generate_signal = MagicMock(
        return_value=StrategySignal(
            symbol="BTCUSDC", signal="SELL", confidence=0.90, entry_price=100.0, strategy="combined"
        )
    )
    de.regime_detector.detect = MagicMock(
        return_value=MagicMock(regime="TRENDING", weights=MagicMock(return_value={}))
    )
    res = await de.evaluate_symbol("BTCUSDC", bars, existing, 1, [], False)
    assert res is None
    assert "opposing flatten disabled" in (de.last_evaluation.get("reason") or "")


@pytest.mark.asyncio
async def test_shadow_tracker_rejects_synthetic_and_drifted_bars_and_dedupes_aliases(monkeypatch):
    from backend.database.models import ShadowOutcome, TradingSignal
    from backend.services import shadow_tracker as st

    assert st.binance_klines_symbol_for_shadow("BTCUSD") == "BTCUSDT"
    assert st.binance_klines_symbol_for_shadow("ETHUSD") == "ETHUSDT"
    assert st.binance_klines_symbol_for_shadow("EURUSD") is None
    assert st.canonical_shadow_symbol("BTCUSDT") == "BTCUSD"

    Session = _mem_session()
    monkeypatch.setattr("backend.database.connection.SessionLocal", Session)
    now = datetime.now(timezone.utc)

    with Session() as db:
        # Two alias duplicates 5 minutes apart -> only 1 should be scored
        db.add(TradingSignal(
            symbol="BTCUSD", strategy="SLINGSHOT_PULLBACK_REENTRY", direction="BUY",
            confidence=0.8, entry_price=50000.0, stop_loss=49500.0, take_profit=51250.0,
            status="rejected", reasoning="shadow_strategy (SLINGSHOT_PULLBACK_REENTRY) | test",
            timestamp=now - timedelta(hours=3),
        ))
        db.add(TradingSignal(
            symbol="BTCUSDT", strategy="SLINGSHOT_PULLBACK_REENTRY", direction="BUY",
            confidence=0.8, entry_price=50010.0, stop_loss=49510.0, take_profit=51260.0,
            status="rejected", reasoning="shadow_strategy (SLINGSHOT_PULLBACK_REENTRY) | dup",
            timestamp=now - timedelta(hours=3) + timedelta(minutes=5),
        ))
        # Wrong-scale / shifted signal (entry 50,000 vs FX-scale bar 1.08) -> rejected as error
        db.add(TradingSignal(
            symbol="EURUSD", strategy="FADE_OVEREXTENSION", direction="BUY",
            confidence=0.78, entry_price=50000.0, stop_loss=49500.0, take_profit=51000.0,
            status="rejected", reasoning="shadow_strategy (FADE_OVEREXTENSION) | drifted",
            timestamp=now - timedelta(hours=3),
        ))
        db.add(TradingSignal(
            symbol="EURAUD", strategy="STRADDLE_VOLATILITY_BRACKET", direction="SELL",
            confidence=0.75, entry_price=1.65, stop_loss=1.66, take_profit=1.63,
            status="rejected", reasoning="shadow_strategy (STRADDLE_VOLATILITY_BRACKET) | synth",
            timestamp=now - timedelta(hours=3),
        ))
        db.commit()

    start = now - timedelta(hours=4)

    async def fetcher(sym):
        if sym == "EURAUD":
            # Synthetic offline trendbars must be stripped and never scored
            return [
                {"open": 1.65, "high": 1.65, "low": 1.60, "close": 1.62, "synthetic": True,
                 "date": (start + timedelta(hours=i)).isoformat()}
                for i in range(8)
            ]
        if sym == "EURUSD":
            return [
                {"open": 1.08, "high": 1.09, "low": 1.07, "close": 1.08,
                 "date": (start + timedelta(hours=i)).isoformat()}
                for i in range(8)
            ]
        return [
            {"open": 50000.0, "high": 51500.0, "low": 49900.0, "close": 51300.0,
             "date": (start + timedelta(hours=i)).isoformat()}
            for i in range(8)
        ]

    stats = await st.run_shadow_update(fetcher, lookback_hours=24, horizon=6)
    assert stats["scored"] == 1
    assert stats["deduped"] == 1
    assert stats["errors"] == 2
    with Session() as db:
        assert db.query(ShadowOutcome).count() == 1
    by_strat = st.shadow_report_by_strategy(days=7)
    assert len(by_strat) == 1
    assert by_strat[0]["strategy"] == "SLINGSHOT_PULLBACK_REENTRY"


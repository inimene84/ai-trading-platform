"""End-to-end experiments on synthetic data (isolated: in-memory DB, mocked broker).

Run:  pytest backend/tests/unit/test_e2e_candidate_experiments.py -s
"""
import time
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database import connection as dbconn
from backend.database.models import Base, Trade, TradingSignal
from backend.services import ctrader_trade_sync as sync
from backend.services.shadow_tracker import classify_gate
from backend.services.signal_candidate_engine import (
    CandidateStatus,
    SignalCandidateEngine,
)


def _features(**over):
    f = {
        "last_close": 1.1000, "atr": 0.0030, "stop_atr": 0.0030, "rsi": 50.0,
        "ema_fast": 1.1000, "ema_slow": 1.1000, "trend": "NEUTRAL", "h1_trend": "NEUTRAL",
        "adx": 18.0, "volatility_pct": 0.10, "recent_high": 1.1030, "recent_low": 1.0970,
    }
    f.update(over)
    return f


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("CTRADER_SYMBOL_BLOCKLIST", "none")
    monkeypatch.setenv("CTRADER_DISABLED_STRATEGIES", "MOMENTUM_TREND_PULSE")
    monkeypatch.setenv("CTRADER_INVERT_SIDE", "false")
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    Session = sessionmaker(bind=eng)
    monkeypatch.setattr(dbconn, "SessionLocal", Session)
    monkeypatch.setattr(sync, "SessionLocal", Session)
    return Session


async def _scan(engine, feats, universe=("EURUSD",)):
    bars = [{"close": 1.1, "high": 1.101, "low": 1.099, "volume": 100}] * 30
    with patch("backend.services.signal_candidate_engine.ctrader_service.get_trendbars", return_value=bars), \
         patch.object(engine, "_compute_features", return_value=feats), \
         patch.object(engine, "_attach_stop_atr", new_callable=AsyncMock), \
         patch.object(engine, "_fx_gate_mode", return_value="off"), \
         patch.object(engine, "_has_open_position", return_value=False), \
         patch.object(engine, "_portfolio_risk_breach", return_value=None), \
         patch("backend.services.signal_candidate_engine.is_venue_open", return_value=True):
        return await engine.scan_markets(universe=list(universe), timeframe="M5")


@pytest.mark.asyncio
async def test_A_straddle_goes_to_shadow_log_not_queue(env):
    eng = SignalCandidateEngine()
    out = await _scan(eng, _features())
    with env() as db:
        rows = db.query(TradingSignal).all()
        print("\n[A] STRADDLE queue:", out, "| shadow rows:", [(r.strategy, r.direction, r.status) for r in rows])
        assert out == []
        assert rows and rows[0].strategy == "STRADDLE_VOLATILITY_BRACKET"
        assert classify_gate(rows[0].reasoning, rows[0].status) == "shadow_strategy"


@pytest.mark.asyncio
async def test_B_fade_goes_to_shadow_log_not_queue(env):
    eng = SignalCandidateEngine()
    out = await _scan(eng, _features(rsi=20.0, ema_slow=1.1100, recent_low=1.0950, volatility_pct=0.6))
    with env() as db:
        rows = db.query(TradingSignal).all()
        print("\n[B] FADE queue:", out, "| shadow rows:", [(r.strategy, r.direction, r.status, classify_gate(r.reasoning, r.status)) for r in rows])
        assert out == []
        assert rows and rows[0].strategy == "FADE_OVEREXTENSION"
        assert classify_gate(rows[0].reasoning, rows[0].status) == "shadow_strategy"


@pytest.mark.asyncio
async def test_C_slingshot_goes_to_shadow_log(env):
    eng = SignalCandidateEngine()
    out = await _scan(eng, _features(trend="BULLISH", rsi=38.0, volatility_pct=0.6))
    with env() as db:
        rows = db.query(TradingSignal).all()
        print("\n[C] SLINGSHOT queue:", out, "| shadow rows:", [(r.strategy, r.direction) for r in rows])
    assert out == []
    assert any(r.strategy == "SLINGSHOT_PULLBACK_REENTRY" for r in rows)


@pytest.mark.asyncio
async def test_D_paper_execution_blocks_second_entry_and_is_not_ghost_closed(env):
    eng = SignalCandidateEngine()
    with patch("backend.services.signal_candidate_engine.is_shadow_strategy", return_value=False):
        out = await _scan(eng, _features())
    cand = out[0]
    now = int(time.time())
    cand["status"] = CandidateStatus.READY
    cand["earliest_exec_at"], cand["latest_exec_at"] = now - 5, now + 600
    sim = {"status": "simulated", "broker": "ctrader:paper", "symbol": "EURUSD", "direction": "BUY",
           "quantity": 0.01, "price": 1.1, "order_id": "sim_ct_1700000000000"}
    with patch("backend.services.signal_candidate_engine.ctrader_service.ensure_connected", return_value=True), \
         patch("backend.services.signal_candidate_engine.ctrader_service.has_credentials", return_value=False), \
         patch("backend.services.signal_candidate_engine.ctrader_service.get_positions", return_value=[]), \
         patch("backend.services.signal_candidate_engine.ctrader_service.get_spread_pips", return_value=0.5), \
         patch("backend.services.signal_candidate_engine.ctrader_service.place_order", return_value=sim) as po, \
         patch("backend.services.signal_candidate_engine.is_shadow_strategy", return_value=False), \
         patch("backend.services.portfolio_risk_manager.is_shadow_strategy", return_value=False), \
         patch.object(eng, "_ctrader_venue_closed", return_value=False), \
         patch.object(eng, "_ctrader_entry_cutoff", return_value=False), \
         patch.object(eng, "_portfolio_risk_breach", return_value=None), \
         patch("backend.services.signal_candidate_engine.live_ctrader_orders_allowed", return_value=False):
        first = await eng.execute_candidate(cand["id"], force=False)
        print("\n[D] first execute FULL:", first, "|", {k: first.get(k) for k in ("success", "error", "order_id")}, "place_order calls:", po.call_count)

        # Second identical candidate must be refused (one position per symbol)
        eng.candidates["dup"] = dict(cand, id="dup", status=CandidateStatus.READY,
                                     earliest_exec_at=now - 5, latest_exec_at=now + 600)
        second = await eng.execute_candidate("dup", force=False)
        print("[D] second execute:", {k: second.get(k) for k in ("success", "skipped", "error")}, "place_order calls:", po.call_count)

    assert first["success"] is True
    assert po.call_count == 1, "second entry on same symbol must not reach the broker"
    assert second["success"] is False

    # conftest stubs persist inside the engine; call the real one to check the DB side
    sync.persist_ctrader_execution(symbol="EURUSD", direction="BUY", quantity=0.01, entry_price=1.1000,
                                   stop_loss=1.0970, take_profit=1.1060, strategy="STRADDLE_VOLATILITY_BRACKET",
                                   order_id="sim_ct_1700000000000",
                                   notes="cTrader order sim_ct_1700000000000 placed (simulated)")
    with env() as db:
        rows = db.query(Trade).all()
        print("[D] trade rows:", [(r.symbol, r.broker, r.mode, r.status, r.broker_order_id) for r in rows])
    print("[D] open symbols seen by duplicate guard:", sync.open_ctrader_db_symbols())
    assert "EURUSD" in sync.open_ctrader_db_symbols(), "sim opens must count for one-position-per-symbol"

    from unittest.mock import MagicMock
    from backend.services.ctrader_trade_sync import reconcile_ctrader_positions

    other = [{"symbol": "GBPJPY", "side": "BUY", "quantity": 0.01, "entry_price": 190.0, "position_id": "x1"}]
    # 1) reconcile with a neutral mark must NOT ghost-close the sim row
    b = MagicMock(); b.get_mark_price.return_value = 1.1010; b.quote_to_usd_rate.return_value = 1.0; b.CONTRACT_UNITS_PER_LOT = 100_000
    b.units_per_lot = None
    with env() as db:
        res = reconcile_ctrader_positions(db, live_positions=other, broker=b)
        row = db.query(Trade).filter(Trade.symbol == "EURUSD").one()
        print("[D] reconcile (mark 1.1010):", res, "| sim row:", row.status, row.pnl)
        assert row.status == "open" and not row.pnl
    # 2) mark touches TP -> own settlement at TP level with own P&L
    b.get_mark_price.return_value = 1.1065
    with env() as db:
        reconcile_ctrader_positions(db, live_positions=other, broker=b)
        row = db.query(Trade).filter(Trade.symbol == "EURUSD").one()
        print("[D] mark at TP:", row.status, row.exit_price, row.pnl, "|", row.notes[-45:])
        assert row.status == "closed" and row.exit_price == 1.1060 and row.pnl > 0
    assert "EURUSD" not in sync.open_ctrader_db_symbols(), "symbol is released after settlement"

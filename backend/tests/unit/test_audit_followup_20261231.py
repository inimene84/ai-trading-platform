"""Follow-up audit fixes (2026-12-31 evening): twin pnl>=0, hard lot ceiling,
TREND_D1 flow-neutral drawdown, Binance SL cooldown reconstruction/duration."""
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.database.connection import Base
from backend.services.signal_candidate_engine import CandidateStatus, SignalCandidateEngine
from backend.services.trading_loop import TradingLoopService
from backend.services import trend_d1 as td


def _twin_engine(pnl):
    engine = SignalCandidateEngine()
    now = int(time.time())
    engine.candidates = {
        "t-1": {
            "id": "t-1",
            "symbol": "BTCUSD",
            "strategy": "DONCHIAN_H1_BREAKOUT",
            "direction": "BUY",
            "status": CandidateStatus.EXECUTED,
            "executed_at": datetime.fromtimestamp(now - 600, tz=timezone.utc).isoformat(),
            "pnl": pnl,
        }
    }
    return engine, now


def test_breakeven_twin_does_not_block():
    engine, now = _twin_engine(0.0)
    assert engine._has_recent_executed_twin("BTCUSD", "DONCHIAN_H1_BREAKOUT", "BUY", now_ts=now) is False


def test_losing_twin_still_blocks():
    engine, now = _twin_engine(-0.01)
    assert engine._has_recent_executed_twin("BTCUSD", "DONCHIAN_H1_BREAKOUT", "BUY", now_ts=now) is True


def test_hard_lot_ceiling_default_is_1(monkeypatch):
    monkeypatch.delenv("CTRADER_HARD_MAX_LOTS", raising=False)
    monkeypatch.setenv("CTRADER_MAX_STOP_USD", "18.0")
    engine = SignalCandidateEngine()
    with patch("backend.services.signal_candidate_engine.ctrader_service.units_per_lot", return_value=1.0),          patch("backend.services.signal_candidate_engine.ctrader_service.quote_to_usd_rate", return_value=1.0):
        # Tiny stop would imply huge lots; ceiling must cap at 1.0.
        cap = engine._ctrader_risk_based_max_lots("ETHUSD", 2700.0, 0.5, 4.2)
    assert cap == pytest.approx(1.0)


def _trend_session():
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng)()


def test_trend_d1_drawdown_ignores_later_symbol_inflows():
    from backend.database.models import TrendD1Daily, TrendD1State

    s = _trend_session()
    # BTC/ETH start at 5000 each on day 1; ADA joins later with 1250 new capital.
    for sym, start in (("BTCUSDT", 5000.0), ("ETHUSDT", 5000.0), ("ADAUSDT", 1250.0)):
        s.add(TrendD1State(variant="A", symbol=sym, cash=start, units=0.0, target_weight=0.0,
                           start_equity=start, peak_equity=start, last_equity=start))
    rows = [
        ("BTCUSDT", "2026-12-04", 5000.0), ("ETHUSDT", "2026-12-04", 5000.0),
        ("BTCUSDT", "2026-12-05", 5000.0), ("ETHUSDT", "2026-12-05", 4994.0),
        ("BTCUSDT", "2026-12-06", 5000.0), ("ETHUSDT", "2026-12-06", 5000.0),
        ("BTCUSDT", "2026-12-07", 5000.0), ("ETHUSDT", "2026-12-07", 5001.0), ("ADAUSDT", "2026-12-07", 1249.0),
        ("BTCUSDT", "2026-12-08", 5000.0), ("ETHUSDT", "2026-12-08", 5002.0), ("ADAUSDT", "2026-12-08", 1250.0),
    ]
    for sym, date, eq in rows:
        s.add(TrendD1Daily(variant="A", symbol=sym, date=date, close=1.0, equity=eq, paper_ret=0.0))
    s.commit()
    dd = td.portfolio_drawdown(s, "A")
    # Worst dip: day 2, -6 on 10,000 = 0.06%. The old code reported ~42.9%.
    assert dd == pytest.approx(0.0006, abs=1e-6)
    ps = td.portfolio_series(s, "A")
    assert float(ps["paper_ret"].iloc[0]) == pytest.approx(0.0)
    # ADA's first day: base includes its 1250 start, so inflow is not a gain.
    assert float(ps["paper_ret"].loc["2026-12-07"]) == pytest.approx((11250.0 / 11250.0) - 1.0, abs=1e-9)


def _loop(**risk):
    loop = TradingLoopService()
    loop._pyramid_mode = False
    base = dict(sl_cooldown_minutes=30, opinion_close_cooldown_min=30)
    base.update(risk)
    loop.risk_config = SimpleNamespace(**base)
    return loop


def _db_with(trades):
    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.limit.return_value.all.return_value = trades
    return db


def test_reconstruct_cooldowns_skips_winning_closes():
    loop = _loop()
    recent = (datetime.now(timezone.utc) - timedelta(minutes=5)).replace(tzinfo=None)
    trades = [
        SimpleNamespace(symbol="ETHUSDC", status="closed", closed_at=recent, pnl=12.0),
        SimpleNamespace(symbol="SOLUSDC", status="closed", closed_at=recent, pnl=-3.0),
        SimpleNamespace(symbol="BNBUSDC", status="closed", closed_at=recent, pnl=None),
    ]
    with patch("backend.services.trading_loop.SessionLocal", return_value=_db_with(trades)):
        loop._reconstruct_cooldowns()
    assert "SOLUSDC" in loop._sl_cooldown
    assert "ETHUSDC" not in loop._sl_cooldown
    assert "BNBUSDC" not in loop._sl_cooldown


def test_reconstruct_window_uses_sl_cooldown_minutes():
    loop = _loop(sl_cooldown_minutes=30, opinion_close_cooldown_min=240)
    old = (datetime.now(timezone.utc) - timedelta(minutes=90)).replace(tzinfo=None)
    trades = [SimpleNamespace(symbol="SOLUSDC", status="closed", closed_at=old, pnl=-3.0)]
    with patch("backend.services.trading_loop.SessionLocal", return_value=_db_with(trades)):
        loop._reconstruct_cooldowns()
    assert "SOLUSDC" not in loop._sl_cooldown


def test_cooldown_check_uses_sl_cooldown_minutes():
    import inspect
    src = inspect.getsource(TradingLoopService)
    assert 'if elapsed < getattr(self.risk_config, "sl_cooldown_minutes", 30):' in src
    assert 'if elapsed < getattr(self.risk_config, "opinion_close_cooldown_min", 30):' not in src

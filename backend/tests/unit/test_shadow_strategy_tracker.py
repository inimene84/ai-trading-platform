"""Unit tests for shadow_strategy_tracker (persistence, resolution, dedupe, isolation)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from backend.services.shadow_strategy_tracker import (
    ensure_shadow_strategy_schema,
    get_shadow_summary,
    list_shadow_trades,
    record_shadow_strategy_candidate,
    resolve_open_shadow_trades,
    resolve_shadow_trade,
)


@pytest.fixture()
def db_session_factory():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    ensure_shadow_strategy_schema(engine)
    return sessionmaker(bind=engine, autocommit=False, autoflush=False)


def _bar(ts_epoch: float, h: float, l: float, c: float, synthetic: bool = False) -> dict:
    b = {
        "time": int(ts_epoch),
        "open": c,
        "high": h,
        "low": l,
        "close": c,
        "volume": 10,
    }
    if synthetic:
        b["synthetic"] = True
    return b


def test_persist_candidate_and_dedupe(db_session_factory):
    sig_dt = datetime(2026, 12, 30, 12, 5, 0, tzinfo=timezone.utc)
    row1 = record_shadow_strategy_candidate(
        symbol="XAUUSD",
        strategy="STRADDLE_VOLATILITY_BRACKET",
        direction="BUY",
        entry_price=2650.0,
        stop_loss=2640.0,
        take_profit=2670.0,
        broker="ctrader",
        signal_time=sig_dt,
        bar_ts=1798632000,
        size=0.01,
        risk_usd=10.0,
        confidence=0.78,
        reason="pre-event compression",
        session_factory=db_session_factory,
    )
    assert row1 is not None

    # Duplicate log on same bar must be ignored
    dup = record_shadow_strategy_candidate(
        symbol="XAUUSD",
        strategy="STRADDLE_VOLATILITY_BRACKET",
        direction="BUY",
        entry_price=2650.5,
        stop_loss=2640.0,
        take_profit=2670.0,
        broker="ctrader",
        signal_time=sig_dt + timedelta(minutes=2),
        bar_ts=1798632000,
        size=0.01,
        risk_usd=10.0,
        session_factory=db_session_factory,
    )
    assert dup is None

    # Next bar is accepted
    row2 = record_shadow_strategy_candidate(
        symbol="XAUUSD",
        strategy="STRADDLE_VOLATILITY_BRACKET",
        direction="BUY",
        entry_price=2651.0,
        stop_loss=2641.0,
        take_profit=2671.0,
        broker="ctrader",
        signal_time=sig_dt + timedelta(hours=1),
        bar_ts=1798635600,
        size=0.01,
        risk_usd=10.0,
        session_factory=db_session_factory,
    )
    assert row2 is not None and row2 != row1
    trades = list_shadow_trades(session_factory=db_session_factory)
    assert len(trades) == 2
    assert trades[0]["broker"] == "ctrader"
    assert trades[0]["risk_usd"] == 10.0


def test_resolution_tp_sl_same_bar_and_timeout():
    t0 = 1798632000.0

    # TP hit on bar 2
    res_tp = resolve_shadow_trade(
        "BUY", 100.0, 95.0, 110.0, t0,
        [_bar(t0 + 300, 103, 98, 102), _bar(t0 + 600, 111, 101, 109)],
        max_hold_hours=48.0,
    )
    assert res_tp is not None
    assert res_tp.status == "tp"
    assert res_tp.exit_price == 110.0
    assert res_tp.pnl_r == pytest.approx(2.0)

    # SL hit for SELL
    res_sl = resolve_shadow_trade(
        "SELL", 100.0, 105.0, 90.0, t0,
        [_bar(t0 + 300, 106, 99, 104)],
        max_hold_hours=48.0,
    )
    assert res_sl is not None
    assert res_sl.status == "sl"
    assert res_sl.exit_price == 105.0
    assert res_sl.pnl_r == pytest.approx(-1.0)

    # Same-bar SL+TP must resolve conservatively as SL
    res_both = resolve_shadow_trade(
        "BUY", 100.0, 95.0, 110.0, t0,
        [_bar(t0 + 300, 115, 90, 108)],
        max_hold_hours=48.0,
    )
    assert res_both is not None
    assert res_both.status == "sl"
    assert res_both.pnl_r == pytest.approx(-1.0)

    # Timeout with mark-to-market R
    res_to = resolve_shadow_trade(
        "BUY", 100.0, 95.0, 110.0, t0,
        [_bar(t0 + 3600, 104, 98, 102), _bar(t0 + 48 * 3600, 105, 99, 102.5)],
        max_hold_hours=48.0,
    )
    assert res_to is not None
    assert res_to.status == "timeout"
    assert res_to.exit_price == 102.5
    assert res_to.pnl_r == pytest.approx(0.5)


def test_synthetic_bars_rejected(db_session_factory):
    t0 = 1798632000.0
    sig_dt = datetime.fromtimestamp(t0, tz=timezone.utc)
    record_shadow_strategy_candidate(
        symbol="XAUUSD",
        strategy="STRADDLE_VOLATILITY_BRACKET",
        direction="BUY",
        entry_price=2650.0,
        stop_loss=2640.0,
        take_profit=2670.0,
        broker="ctrader",
        signal_time=sig_dt,
        risk_usd=10.0,
        session_factory=db_session_factory,
    )

    async def fake_synthetic_fetcher(sym, brk, earliest_ep):
        return ([_bar(t0 + 300, 2700, 2645, 2690, synthetic=True)], "M5")

    stats = asyncio.run(
        resolve_open_shadow_trades(
            bars_fetcher=fake_synthetic_fetcher,
            session_factory=db_session_factory,
            now_epoch=t0 + 600,
        )
    )
    assert stats["no_bars"] == 1
    assert stats["resolved_tp"] == 0
    trades = list_shadow_trades(session_factory=db_session_factory)
    assert trades[0]["status"] == "open"


def test_summary_and_sql_view(db_session_factory):
    now = datetime.now(timezone.utc) - timedelta(hours=2)
    t0 = now.timestamp()
    # Trade 1: win +2R ($20)
    record_shadow_strategy_candidate(
        symbol="EURUSD", strategy="STRADDLE_VOLATILITY_BRACKET", direction="SELL",
        entry_price=1.1000, stop_loss=1.1050, take_profit=1.0900,
        broker="ctrader", signal_time=now, bar_ts=int(t0), risk_usd=10.0,
        session_factory=db_session_factory,
    )
    # Trade 2: loss -1R (-$10)
    record_shadow_strategy_candidate(
        symbol="EURUSD", strategy="STRADDLE_VOLATILITY_BRACKET", direction="SELL",
        entry_price=1.1000, stop_loss=1.1050, take_profit=1.0900,
        broker="ctrader", signal_time=now + timedelta(minutes=30), bar_ts=int(t0 + 1800), risk_usd=10.0,
        session_factory=db_session_factory,
    )

    async def real_fetcher(sym, brk, earliest_ep):
        return ([
            _bar(t0 + 600, 1.1010, 1.0890, 1.0900),
            _bar(t0 + 2400, 1.1060, 1.0990, 1.1055),
        ], "M5")

    stats = asyncio.run(
        resolve_open_shadow_trades(
            bars_fetcher=real_fetcher,
            session_factory=db_session_factory,
            now_epoch=t0 + 3600,
        )
    )
    assert stats["resolved_tp"] == 1
    assert stats["resolved_sl"] == 1

    summary = get_shadow_summary(windows=(7, 14, 30), session_factory=db_session_factory)
    w7 = summary["windows"]["7d"]
    assert w7["overall"]["closed_n"] == 2
    assert w7["overall"]["win_rate"] == pytest.approx(0.5)
    assert w7["overall"]["total_r"] == pytest.approx(1.0)
    assert w7["overall"]["profit_factor"] == pytest.approx(2.0)
    assert w7["overall"]["max_dd_r"] == pytest.approx(1.0)
    assert w7["overall"]["total_pnl_usd"] == pytest.approx(10.0)

    db = db_session_factory()
    try:
        view_rows = db.execute(text("SELECT * FROM v_shadow_strategy_summary")).mappings().all()
        assert len(view_rows) == 1
        assert view_rows[0]["closed_n"] == 2
        assert view_rows[0]["total_r"] == pytest.approx(1.0)
    finally:
        db.close()


def test_shadow_candidate_does_not_affect_live_queue_or_cooldowns(monkeypatch, db_session_factory):
    from backend.services.signal_candidate_engine import SignalCandidateEngine
    import backend.services.shadow_strategy_tracker as sst

    orig_record = sst.record_shadow_strategy_candidate
    monkeypatch.setattr(
        sst,
        "record_shadow_strategy_candidate",
        lambda **kw: orig_record(**{**kw, "session_factory": db_session_factory}),
    )

    eng = SignalCandidateEngine()
    assert len(eng.candidates) == 0
    assert len(eng._symbol_cooldowns) == 0
    eng._record_shadow_signal(
        "XAUUSD",
        {
            "strategy": "STRADDLE_VOLATILITY_BRACKET",
            "direction": "BUY",
            "entry_price": 2650.0,
            "stop_loss": 2640.0,
            "take_profit": 2670.0,
            "confidence": 0.8,
            "reason": "test isolation",
        },
        int(datetime.now(timezone.utc).timestamp()),
        broker="ctrader",
        size_data={"lots": 0.01, "actual_stop_usd": 10.0},
    )
    # Shadow candidate must never enter live candidates queue or set cooldowns
    assert len(eng.candidates) == 0
    assert len(eng._symbol_cooldowns) == 0
    trades = list_shadow_trades(session_factory=db_session_factory)
    assert len(trades) == 1
    assert trades[0]["symbol"] == "XAUUSD"

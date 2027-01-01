"""Unit tests for the shadow-only limit-pullback entry logger."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from backend.services import shadow_limit_pullback as slp
from backend.services.shadow_strategy_tracker import resolve_open_shadow_trades

T0 = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
E0 = T0.timestamp()


@pytest.fixture()
def env(monkeypatch):
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    sf = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    monkeypatch.setattr(slp, "_schema_done", False)
    monkeypatch.setenv("SHADOW_LIMIT_PULLBACK_ENABLED", "true")
    monkeypatch.delenv("SHADOW_LIMIT_PULLBACK_OFFSET_ATR", raising=False)
    monkeypatch.delenv("SHADOW_LIMIT_PULLBACK_TTL_HOURS", raising=False)
    slp.ensure_schema(engine)
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS trades (id INTEGER PRIMARY KEY, timestamp DATETIME, symbol TEXT,"
            " direction TEXT, quantity REAL, entry_price REAL, exit_price REAL, stop_loss REAL,"
            " status TEXT, pnl REAL, strategy TEXT, broker_metadata TEXT)"
        ))
    return engine, sf


def _bars(start, step, rows):
    out = []
    for i, (o, h, low, c) in enumerate(rows):
        out.append({"time": int(start + i * step), "open": o, "high": h, "low": low, "close": c})
    return out


def _flat(start, step, n, px=100.0, rng=2.0):
    return _bars(start, step, [(px, px + rng / 2, px - rng / 2, px)] * n)


def test_limit_price_sides():
    assert slp.limit_price_for("BUY", 100.0, 4.0, 0.25) == pytest.approx(99.0)
    assert slp.limit_price_for("SELL", 100.0, 4.0, 0.25) == pytest.approx(101.0)


def test_disabled_records_nothing(env, monkeypatch):
    engine, sf = env
    monkeypatch.setenv("SHADOW_LIMIT_PULLBACK_ENABLED", "false")
    rid = asyncio.run(slp.record_signal(
        symbol="BTCUSD", strategy="DONCHIAN_H1_BREAKOUT", direction="BUY",
        signal_price=100.0, stop_loss=97.0, take_profit=107.0, broker="ctrader",
        signal_time=T0, bars_15m=_flat(E0 - 86400, 900, 50), bars_1h=_flat(E0 - 86400, 3600, 50),
        session_factory=sf, bind=engine,
    ))
    assert rid is None


def test_other_strategy_ignored(env):
    engine, sf = env
    rid = asyncio.run(slp.record_signal(
        symbol="BTCUSD", strategy="STRADDLE_VOLATILITY_BRACKET", direction="BUY",
        signal_price=100.0, stop_loss=97.0, take_profit=107.0, broker="ctrader",
        signal_time=T0, bars_15m=[], bars_1h=[], session_factory=sf, bind=engine,
    ))
    assert rid is None


def _record(engine, sf, direction="BUY", strategy="DONCHIAN_H1_BREAKOUT", symbol="BTCUSD", bar_ts=None):
    sl, tp = (97.0, 107.0) if direction == "BUY" else (103.0, 93.0)
    return asyncio.run(slp.record_signal(
        symbol=symbol, strategy=strategy, direction=direction,
        signal_price=100.0, stop_loss=sl, take_profit=tp, broker="ctrader",
        signal_time=T0, bar_ts=bar_ts,
        bars_15m=_flat(E0 - 86400, 900, 60, rng=1.0),
        bars_1h=_flat(E0 - 4 * 86400, 3600, 60, rng=4.0),
        session_factory=sf, bind=engine,
    ))


def _row(sf, rid):
    db = sf()
    try:
        return dict(db.execute(text("SELECT * FROM shadow_strategy_trades WHERE id=:i"), {"i": rid}).mappings().one())
    finally:
        db.close()


def test_pending_row_uses_1h_atr_and_is_deduped(env):
    engine, sf = env
    rid = _record(engine, sf, bar_ts=int(E0))
    assert rid
    r = _row(sf, rid)
    assert r["status"] == "lp_pending" and r["lp_status"] == "pending"
    assert r["source"] == "shadow_limit_pullback"
    assert r["lp_atr_1h"] == pytest.approx(4.0)
    assert r["lp_atr_15m"] == pytest.approx(1.0)
    assert r["lp_limit_price"] == pytest.approx(99.0)  # 100 - 0.25*4
    assert r["lp_sl_dist"] == pytest.approx(3.0)
    assert r["lp_tp_dist"] == pytest.approx(7.0)
    assert _record(engine, sf, bar_ts=int(E0)) is None


def test_sell_limit_is_above_signal(env):
    engine, sf = env
    rid = _record(engine, sf, direction="SELL")
    assert _row(sf, rid)["lp_limit_price"] == pytest.approx(101.0)


def _fetcher(b15, b5):
    async def f(symbol, interval, limit=1000):
        return b15 if interval == "15m" else b5
    return f


def test_fill_then_tp_and_comparisons(env):
    engine, sf = env
    rid = _record(engine, sf)
    # 5m: first bar dips to 98.9 -> fill at 99.0. Then price rises to TP.
    b5 = _bars(E0, 300, [(100, 100.2, 98.9, 99.5), (99.5, 100.5, 99.4, 100.4)])
    # 15m path after fill: rally to 106.5 (> TP = 99 + 7 = 106)
    b15 = _flat(E0 - 86400, 900, 96, rng=1.0) + _bars(E0, 900, [
        (100, 100.2, 98.9, 99.5),
        (99.5, 101.0, 99.4, 100.8),
        (100.8, 103.0, 100.5, 102.9),
        (102.9, 106.6, 102.8, 106.0),
        (106.0, 107.5, 105.9, 107.2),
    ])
    stats = asyncio.run(slp.resolve_pending(
        bars_fetcher=_fetcher(b15, b5), session_factory=sf, bind=engine, now_epoch=E0 + 2 * 3600,
    ))
    r = _row(sf, rid)
    assert stats["filled"] == 1
    assert r["lp_status"] == "filled"
    assert r["lp_fill_price"] == pytest.approx(99.0)
    assert r["lp_fill_time"] is not None
    assert r["status"] == "lp_closed"
    assert r["exit_reason"] == "TP"
    assert r["pnl_r"] == pytest.approx(7.0 / 3.0, abs=1e-3)
    assert r["stop_loss"] == pytest.approx(96.0)   # re-anchored to fill
    assert r["take_profit"] == pytest.approx(106.0)
    assert r["lp_market_source"] == "simulated"
    assert r["lp_market_r"] is not None
    assert r["lp_short_r"] is not None
    assert r["lp_diff_vs_market_r"] == pytest.approx(r["pnl_r"] - r["lp_market_r"], abs=1e-3)


def test_expires_after_ttl_without_touch(env):
    engine, sf = env
    rid = _record(engine, sf)
    b5 = _flat(E0, 300, 12 * 26, px=101.0, rng=0.5)   # stays above 99 for >24h
    b15 = _flat(E0 - 86400, 900, 96, rng=1.0) + _flat(E0, 900, 4 * 30, px=101.0, rng=0.5)
    asyncio.run(slp.resolve_pending(
        bars_fetcher=_fetcher(b15, b5), session_factory=sf, bind=engine, now_epoch=E0 + 26 * 3600,
    ))
    r = _row(sf, rid)
    assert r["lp_status"] == "expired" and r["status"] == "lp_expired"
    assert r["lp_fill_time"] is None
    s = slp.summarize(days=36500, session_factory=sf, bind=engine)
    assert s["overall"]["expired"] == 1


def test_touch_after_ttl_does_not_fill(env):
    engine, sf = env
    rid = _record(engine, sf)
    rows = [(101, 101.2, 100.8, 101)] * (12 * 25) + [(101, 101.0, 98.0, 99)]
    b5 = _bars(E0, 300, rows)
    b15 = _flat(E0 - 86400, 900, 96, rng=1.0) + _flat(E0, 900, 4 * 30, px=101.0, rng=0.5)
    asyncio.run(slp.resolve_pending(
        bars_fetcher=_fetcher(b15, b5), session_factory=sf, bind=engine, now_epoch=E0 + 27 * 3600,
    ))
    assert _row(sf, rid)["lp_status"] == "expired"


def test_existing_shadow_resolver_ignores_lp_rows(env):
    engine, sf = env
    rid = _record(engine, sf)

    async def fetch(sym, brk, ep):
        return _flat(E0, 300, 100, px=90.0, rng=1.0), "5m"

    asyncio.run(resolve_open_shadow_trades(bars_fetcher=fetch, session_factory=sf, now_epoch=E0 + 3600))
    assert _row(sf, rid)["status"] == "lp_pending"


def test_ctrader_exit_manager_breakeven_locks_profit():
    params = slp._exit_params()
    params.update(be_trig=1.6, be_lock=0.2, tr_start=2.0, tr_dist=0.9, ctrader_em_on=1.0)
    # R = 3. Entry 99. Bar 1 rallies to 104 (>= 1.6R=4.8) -> SL to 99.6. Bar 2 drops -> exit at 99.6.
    bars = [
        (E0, {"open": 99, "high": 104.0, "low": 98.8, "close": 103.5}),
        (E0 + 900, {"open": 103.5, "high": 103.6, "low": 99.0, "close": 99.2}),
    ]
    res = slp.simulate_exit(direction="BUY", entry=99.0, sl_dist=3.0, tp_dist=20.0, bars=bars,
                            exit_model="ctrader_be_trail_r", start_epoch=E0, max_hold_hours=48,
                            fill_bar_first=True, params=params)
    assert res["status"] == "closed"
    assert res["reason"] == "SL_moved"
    assert res["r"] == pytest.approx(0.2, abs=1e-6)


def test_fill_bar_cannot_take_profit():
    bars = [(E0, {"open": 100, "high": 110, "low": 98.9, "close": 109})]
    res = slp.simulate_exit(direction="BUY", entry=99.0, sl_dist=3.0, tp_dist=7.0, bars=bars,
                            exit_model="ctrader_be_trail_r", start_epoch=E0, max_hold_hours=48,
                            fill_bar_first=True, now_epoch=E0 + 1000)
    assert res["status"] == "open"


def test_combined_partial_tp_then_breakeven():
    params = slp._exit_params()
    params.update(partial_on=1.0, partial_atr=1.4, partial_pct=0.5, trail_on=1.0,
                  trail_act_atr=2.0, trail_atr_mult=0.8, cost_rate=0.0012)
    # ATR 1.0, R = 2. Partial at +1.4 -> half closed. Stop to BE+fees. Next bar drops to entry.
    bars = [
        (E0 + 900, {"open": 100, "high": 101.5, "low": 99.9, "close": 101.4}),
        (E0 + 1800, {"open": 101.4, "high": 101.4, "low": 99.5, "close": 99.6}),
    ]
    res = slp.simulate_exit(direction="BUY", entry=100.0, sl_dist=2.0, tp_dist=6.0, bars=bars,
                            exit_model="binance_partial_atr_trail", start_epoch=E0, max_hold_hours=72,
                            params=params, atr_series=[1.0, 1.0])
    assert res["status"] == "closed"
    assert res["reason"].startswith("PARTIAL_TP")
    expected = 0.5 * (1.4 / 2.0) + 0.5 * (100.0 * 0.0012 / 2.0)
    assert res["r"] == pytest.approx(expected, abs=1e-3)


def test_module_never_imports_order_placement():
    import inspect
    src = inspect.getsource(slp)
    for needle in ("place_order", "UnifiedTrading", "amend_position", "close_position"):
        assert needle not in src

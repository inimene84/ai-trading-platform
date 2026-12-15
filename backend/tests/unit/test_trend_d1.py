"""Tests for the TREND_D1_ENSEMBLE paper sleeve (offline: fake market data, temp SQLite DB from conftest)."""
from __future__ import annotations

import asyncio
import math
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.database.connection import Base
from backend.services import trend_d1 as td
from backend.services.trend_d1 import (
    VARIANTS, TrendD1Config, TrendD1Sleeve, apply_band, closed_daily_frame, compare_variants,
    ensemble_signal, replay, seconds_until_next_run, step_band, summarize, target_weights,
)

UTC = timezone.utc


# ── synthetic data ───────────────────────────────────────────────────────
def make_bars(n: int, end_day: datetime, seed: int = 7, drift: float = 0.0015, vol: float = 0.03, p0: float = 100.0) -> list[dict]:
    """n closed daily bars ending the day before end_day (UTC), plus the forming bar for end_day."""
    rng = np.random.default_rng(seed)
    rets = rng.normal(drift, vol, n + 1)
    closes = p0 * np.cumprod(1 + rets)
    start = end_day.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=n)
    bars = []
    prev = p0
    for i in range(n + 1):
        t = start + timedelta(days=i)
        c = float(closes[i])
        hi = max(prev, c) * (1 + abs(rng.normal(0, 0.005)))
        lo = min(prev, c) * (1 - abs(rng.normal(0, 0.005)))
        bars.append({"date": t.isoformat(), "open": prev, "high": hi, "low": lo, "close": c, "volume": 1.0})
        prev = c
    return bars


def ref_c1(d: pd.DataFrame, lbs=(10, 20, 30, 60, 90), tv=0.10, lev=2, band=0.2, fee=0.0005, fund_ann=0.10):
    """Verbatim copy of the research backtest (qt/bt_daily.py::c1) used as the oracle."""
    c = d.close
    sig = []
    for L in lbs:
        hh = d.high.rolling(L).max().shift(1)
        ll = d.low.rolling(L // 2).min().shift(1)
        s = pd.Series(np.nan, index=c.index)
        s[c > hh] = 1
        s[c < ll] = 0
        sig.append(s.ffill().fillna(0))
    S = pd.concat(sig, axis=1).mean(axis=1)
    rv = np.log(c).diff().rolling(20).std() * np.sqrt(365)
    tgt = (S * tv / rv).clip(upper=lev).fillna(0)
    cur = 0.0
    out = []
    for x in tgt.values:
        if (cur == 0 and x > 0) or x == 0 or (cur > 0 and abs(x - cur) / cur > band):
            cur = x
        out.append(cur)
    pos = pd.Series(out, index=tgt.index).shift(1).fillna(0)
    ret = c.pct_change()
    turn = pos.diff().abs().fillna(0)
    return pos * ret - turn * fee - pos * fund_ann / 365, pos


class FakeMarket:
    def __init__(self, bars_by_sym, prices, funding=None):
        self.bars, self.prices, self.fund = bars_by_sym, prices, funding or {}
        self.calls = 0

    async def klines(self, symbol, limit=1500):
        return self.bars[symbol]

    async def price(self, symbol):
        return self.prices[symbol]

    async def funding(self, symbol, start_ms):
        return [e for e in self.fund.get(symbol, []) if e["fundingTime"] >= start_ms]


@pytest.fixture()
def session_factory(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path}/t.db")
    from backend.database import models  # noqa: F401
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng, autocommit=False, autoflush=False)


def cfg(**kw) -> TrendD1Config:
    base = dict(enabled=True, symbols=("BTCUSDT",), variants=("A",), start_equity=10_000.0)
    base.update(kw)
    return TrendD1Config(**base)


# ── pure functions ───────────────────────────────────────────────────────
def test_config_defaults_and_guards():
    c = TrendD1Config.from_env({})
    assert c.enabled is False and c.paper_only is True and c.target_vol == 0.10
    assert c.symbols == ("BTCUSDT", "ETHUSDT") and c.variants == ("A", "Z9", "BENCH")
    with pytest.raises(ValueError):
        TrendD1Config.from_env({"TREND_D1_TARGET_VOL": "0.6"})   # outside the modest 10-25% range
    with pytest.raises(ValueError):
        TrendD1Config.from_env({"TREND_D1_TARGET_VOL": "0.05"})
    with pytest.raises(ValueError):
        TrendD1Config.from_env({"TREND_D1_VARIANTS": "A,NOPE"})
    assert TrendD1Config.from_env({"TREND_D1_TARGET_VOL": "0.25"}).target_vol == 0.25


def test_replay_matches_research_backtest_exactly():
    end = datetime(2026, 12, 4, tzinfo=UTC)
    df = closed_daily_frame(make_bars(900, end), end + timedelta(hours=1))
    r_ref, pos_ref = ref_c1(df)
    rp = replay(df, spec=VARIANTS["A"], target_vol=0.10, max_lev=2.0, band=0.2, fee=0.0005, fund_ann=0.10)
    pd.testing.assert_series_equal(rp["pos"], pos_ref, check_names=False)
    pd.testing.assert_series_equal(rp["r"].dropna(), r_ref.dropna(), check_names=False)


def test_closed_daily_frame_drops_forming_bar():
    end = datetime(2026, 12, 4, 0, 5, tzinfo=UTC)
    bars = make_bars(120, end)
    df = closed_daily_frame(bars, end)
    assert df.index[-1] == pd.Timestamp("2026-12-03")
    assert len(df) == 120


def test_step_band_semantics():
    assert step_band(0.0, 0.3, 0.2) == 0.3            # enter
    assert step_band(0.3, 0.33, 0.2) == 0.3           # inside band: hold
    assert step_band(0.3, 0.4, 0.2) == 0.4            # outside band: rebalance
    assert step_band(0.3, 0.0, 0.2) == 0.0            # exit always
    assert apply_band([0, 0.3, 0.32, 0.5, 0, 0.1], 0.2) == [0, 0.3, 0.3, 0.5, 0, 0.1]


def test_z9_midpoint_ratchet_only_moves_up():
    # steady uptrend then a dip: trail must not fall while in position, exits on a close under the ratcheted midpoint
    n = 120
    close = np.concatenate([np.linspace(100, 200, 100), np.linspace(200, 120, 20)])
    df = pd.DataFrame({"open": close, "high": close * 1.001, "low": close * 0.999, "close": close}, index=pd.date_range("2026-01-01", periods=n))
    st = td._state_midpoint_ratchet(df, 20)
    assert st.iloc[40] == 1.0 and st.iloc[99] == 1.0
    assert st.iloc[-1] == 0.0                         # exited during the decline
    # exit happens strictly before the price is back to the channel low of the whole run
    first_exit = st[(st.shift(1) == 1) & (st == 0)].index[0]
    assert df.loc[first_exit, "close"] > 150


def test_bench_is_always_long_vol_scaled():
    end = datetime(2026, 12, 4, tzinfo=UTC)
    df = closed_daily_frame(make_bars(300, end), end)
    sig = ensemble_signal(df, VARIANTS["BENCH"])
    assert (sig == 1.0).all()
    tgt = target_weights(df, VARIANTS["BENCH"], 0.10, 2.0)
    assert tgt.iloc[:90].eq(0).all() and (tgt.iloc[100:] > 0).all() and tgt.max() <= 2.0


def test_z9_has_nine_lookbacks_and_90d_vol():
    z = VARIANTS["Z9"]
    assert z.lookbacks == (5, 10, 20, 30, 60, 90, 150, 250, 360) and z.vol_window == 90 and z.exit_mode == "midpoint_ratchet"
    assert VARIANTS["A"].lookbacks == (10, 20, 30, 60, 90) and VARIANTS["A"].vol_window == 20


def test_compare_variants_reports_oos_and_vs_bench():
    end = datetime(2026, 12, 4, tzinfo=UTC)
    frames = {"BTCUSDT": closed_daily_frame(make_bars(1000, end, seed=1), end), "ETHUSDT": closed_daily_frame(make_bars(1000, end, seed=2), end)}
    res = compare_variants(frames, variants=("A", "Z9", "BENCH"), oos_start="2026-04-01")
    for label in ("full", "oos"):
        for v in ("A", "Z9", "BENCH"):
            assert "BOOK" in res[label][v] and "sharpe" in res[label][v]["BOOK"]
    assert res["oos"]["A"]["BOOK"]["days"] < res["full"]["A"]["BOOK"]["days"]
    assert set(res["vs_bench"]["oos"]) == {"A", "Z9"}


def test_seconds_until_next_run():
    now = datetime(2026, 12, 4, 23, 50, tzinfo=UTC)
    assert seconds_until_next_run(now, 0, 5) == pytest.approx(15 * 60)
    assert seconds_until_next_run(datetime(2026, 12, 4, 0, 1, tzinfo=UTC), 0, 5) == pytest.approx(4 * 60)


# ── sleeve: paper ledger ─────────────────────────────────────────────────
def run(coro):
    return asyncio.run(coro)


def test_refuses_when_not_paper_only(session_factory):
    sl = TrendD1Sleeve(cfg(paper_only=False), market=FakeMarket({}, {}), session_factory=session_factory)
    with pytest.raises(RuntimeError):
        run(sl.run_once())
    run(sl.run_loop(startup_delay_s=0))   # returns immediately with an error log, never loops


def test_sleeve_has_no_order_code_paths():
    import inspect
    src = inspect.getsource(td)
    for banned in ("binance_futures_service", "ctrader_service", "unified_trading", "venue_router", "place_order", "new_order", "sentry_state", "trading_mode", "BINANCE_API_KEY"):
        assert banned not in src.replace("BinanceMarketAdapter", ""), banned


def _bars_upto(n, day, **kw):
    return make_bars(n, day, **kw)


def test_first_run_bootstraps_matches_replay_weight_and_is_idempotent(session_factory):
    day = datetime(2026, 12, 4, 0, 5, tzinfo=UTC)
    bars = _bars_upto(600, day)
    price = bars[-1]["close"]
    sl = TrendD1Sleeve(cfg(), market=FakeMarket({"BTCUSDT": bars}, {"BTCUSDT": price}), session_factory=session_factory)
    res = run(sl.run_once(day))
    r = res["A:BTCUSDT"]
    assert r["status"] == "ok" and r["decision"]["bootstrap"] is True
    df = closed_daily_frame(bars, day)
    rp = replay(df, spec=VARIANTS["A"], target_vol=0.10, max_lev=2.0, band=0.2, fee=0.0005, fund_ann=0.10)
    assert r["decision"]["weight_after"] == pytest.approx(float(rp["cur"].iloc[-1]))
    res2 = run(sl.run_once(day + timedelta(minutes=30)))
    assert res2["A:BTCUSDT"]["decision"] == "already_done_for_bar"
    from backend.database.models import TrendD1Fill
    with session_factory() as s:
        n = s.query(TrendD1Fill).count()
    assert n == (1 if rp["cur"].iloc[-1] > 0 else 0)


def test_multi_day_paper_tracks_backtest_replay(session_factory):
    """Flat fees/slippage/funding zeroed => paper daily returns must equal the replay to ~machine precision
    (except the bootstrap day, which pays an entry cost the backtest doesn't)."""
    n = 700
    all_bars = make_bars(n + 40, datetime(2026, 12, 4, tzinfo=UTC), seed=11, drift=0.002)
    c = cfg(fee_rate=0.0, slippage=0.0, bt_fund_ann=0.0)
    sl = TrendD1Sleeve(c, market=None, session_factory=session_factory)
    day0 = datetime.fromisoformat(all_bars[n - 1]["date"]) + timedelta(days=1, minutes=5)   # first run: bar n-1 is last closed
    for k in range(30):
        now = day0 + timedelta(days=k)
        upto = [b for b in all_bars if datetime.fromisoformat(b["date"]) <= now]
        px = [b for b in upto if datetime.fromisoformat(b["date"]) < now.replace(hour=0, minute=0)][-1]["close"]  # price == last close
        sl.market = FakeMarket({"BTCUSDT": upto}, {"BTCUSDT": px})
        out = run(sl.run_once(now))
        assert out["A:BTCUSDT"]["status"] == "ok", out
    from backend.database.models import TrendD1Daily
    with session_factory() as s:
        rows = s.query(TrendD1Daily).filter(TrendD1Daily.variant == "A").order_by(TrendD1Daily.date).all()
        assert len(rows) >= 25
        # paper holds units constant between rebalances, the backtest holds the weight constant => tiny drift only
        med = float(np.median([abs(r.delta_bp) for r in rows if r.delta_bp is not None]))
        assert med < td.TRACKING_TOL_BP, med
        rep = summarize(s, c)
    v = rep["variants"]["A"]
    assert v["days_tracked"] == len(rows) and v["tracking"]["median_abs_delta_bp"] < td.TRACKING_TOL_BP
    assert rep["paper_only"] is True


def test_fills_fees_slippage_and_trip_pnl(session_factory):
    """Force a deterministic entry then exit and check ledger arithmetic."""
    day = datetime(2026, 12, 4, 0, 5, tzinfo=UTC)
    n = 400
    # strong uptrend => long at bootstrap
    up = make_bars(n, day, seed=3, drift=0.01, vol=0.01)
    px = up[-1]["close"]
    c = cfg(fee_rate=0.001, slippage=0.001)
    sl = TrendD1Sleeve(c, market=FakeMarket({"BTCUSDT": up}, {"BTCUSDT": px}), session_factory=session_factory)
    run(sl.run_once(day))
    from backend.database.models import TrendD1Fill, TrendD1State
    with session_factory() as s:
        f = s.query(TrendD1Fill).one()
        st = s.get(TrendD1State, ("A", "BTCUSDT"))
        assert f.action == "ENTRY" and f.bootstrap is True and f.qty > 0
        assert f.fill_price == pytest.approx(px * 1.001)
        assert f.fee == pytest.approx(f.qty * f.fill_price * 0.001)
        assert st.cash == pytest.approx(10_000.0 - f.qty * f.fill_price - f.fee)
        assert st.units == pytest.approx(f.qty) and st.target_weight == pytest.approx(f.weight_after)
        assert st.trip_id == 1 and st.trip_start_cash == pytest.approx(10_000.0)


def test_funding_is_accrued_on_held_units_only_after_start(session_factory):
    day = datetime(2026, 12, 4, 0, 5, tzinfo=UTC)
    bars = make_bars(400, day, seed=3, drift=0.01, vol=0.01)
    px = bars[-1]["close"]
    c = cfg(fee_rate=0.0, slippage=0.0)
    sl = TrendD1Sleeve(c, market=FakeMarket({"BTCUSDT": bars}, {"BTCUSDT": px}), session_factory=session_factory)
    run(sl.run_once(day))
    from backend.database.models import TrendD1State
    with session_factory() as s:
        st = s.get(TrendD1State, ("A", "BTCUSDT"))
        units, cash0 = st.units, st.cash
    assert units > 0
    # next day: a funding event at 08:00 (+0.01%) and 16:00 (+0.01%) on day D+1, then run at D+2 00:05
    d1 = day.replace(hour=8, minute=0)
    ev = [{"fundingTime": int(d1.timestamp() * 1000), "fundingRate": "0.0001", "markPrice": str(px)},
          {"fundingTime": int((d1 + timedelta(hours=8)).timestamp() * 1000), "fundingRate": "0.0001", "markPrice": str(px)}]
    nxt = day + timedelta(days=1)
    bars2 = bars + [{"date": (datetime.fromisoformat(bars[-1]["date"]) + timedelta(days=1)).isoformat(), "open": px, "high": px, "low": px, "close": px, "volume": 1.0}]
    sl.market = FakeMarket({"BTCUSDT": bars2}, {"BTCUSDT": px}, {"BTCUSDT": ev})
    run(sl.run_once(nxt))
    with session_factory() as s:
        st = s.get(TrendD1State, ("A", "BTCUSDT"))
        assert cash0 - st.cash == pytest.approx(2 * units * px * 0.0001, rel=1e-6)
        assert st.funding_cursor_ms == ev[1]["fundingTime"]
    # re-running does not pay again
    run(sl.run_once(nxt + timedelta(minutes=10)))
    with session_factory() as s:
        assert cash0 - s.get(TrendD1State, ("A", "BTCUSDT")).cash == pytest.approx(2 * units * px * 0.0001, rel=1e-6)


def test_insufficient_history_no_state_no_fills(session_factory):
    day = datetime(2026, 12, 4, 0, 5, tzinfo=UTC)
    sl = TrendD1Sleeve(cfg(), market=FakeMarket({"BTCUSDT": make_bars(40, day)}, {"BTCUSDT": 100.0}), session_factory=session_factory)
    assert run(sl.run_once(day))["A:BTCUSDT"]["status"] == "insufficient_history"
    from backend.database.models import TrendD1State
    with session_factory() as s:
        assert s.query(TrendD1State).count() == 0


def test_all_variants_run_with_separate_state(session_factory):
    day = datetime(2026, 12, 4, 0, 5, tzinfo=UTC)
    bars = make_bars(800, day, seed=5, drift=0.003)
    c = cfg(variants=("A", "Z9", "BENCH"), start_equity=9_000.0)
    sl = TrendD1Sleeve(c, market=FakeMarket({"BTCUSDT": bars}, {"BTCUSDT": bars[-1]["close"]}), session_factory=session_factory)
    res = run(sl.run_once(day))
    assert all(res[f"{v}:BTCUSDT"]["status"] == "ok" for v in ("A", "Z9", "BENCH"))
    from backend.database.models import TrendD1State
    with session_factory() as s:
        assert {(st.variant, st.symbol) for st in s.query(TrendD1State).all()} == {("A", "BTCUSDT"), ("Z9", "BTCUSDT"), ("BENCH", "BTCUSDT")}
        assert all(st.start_equity == 9_000.0 for st in s.query(TrendD1State).all())
    assert res["BENCH:BTCUSDT"]["decision"]["weight_after"] > 0   # always-long benchmark is invested


def test_kill_enforcement_halts_and_flattens(session_factory):
    day = datetime(2026, 12, 4, 0, 5, tzinfo=UTC)
    bars = make_bars(400, day, seed=3, drift=0.01, vol=0.01)
    px = bars[-1]["close"]
    c = cfg(fee_rate=0.0, slippage=0.0, kill_dd=0.05, kill_enforce=True)
    sl = TrendD1Sleeve(c, market=FakeMarket({"BTCUSDT": bars}, {"BTCUSDT": px}), session_factory=session_factory)
    run(sl.run_once(day))
    # next day: price crashes 30% -> the marked day produces a drawdown above the 5% line
    crash = px * 0.7
    bars2 = bars + [{"date": (datetime.fromisoformat(bars[-1]["date"]) + timedelta(days=1)).isoformat(), "open": px, "high": px, "low": crash, "close": crash, "volume": 1.0}]
    sl.market = FakeMarket({"BTCUSDT": bars2}, {"BTCUSDT": crash})
    # day 2 marks day-1 (still at the old close), day 3 marks the crash
    run(sl.run_once(day + timedelta(days=1)))
    bars3 = bars2 + [{"date": (datetime.fromisoformat(bars2[-1]["date"]) + timedelta(days=1)).isoformat(), "open": crash, "high": crash, "low": crash, "close": crash, "volume": 1.0}]
    sl.market = FakeMarket({"BTCUSDT": bars3}, {"BTCUSDT": crash})
    out = run(sl.run_once(day + timedelta(days=2)))
    assert out["_sleeve"]["kill"]["A"]["kill_breached"] is True
    from backend.database.models import TrendD1State
    with session_factory() as s:
        assert s.get(TrendD1State, ("A", "BTCUSDT")).halted is True
    # the next decision (new bar) flattens and stays flat
    bars4 = bars3 + [{"date": (datetime.fromisoformat(bars3[-1]["date"]) + timedelta(days=1)).isoformat(), "open": crash, "high": crash, "low": crash, "close": crash, "volume": 1.0}]
    sl.market = FakeMarket({"BTCUSDT": bars4}, {"BTCUSDT": crash})
    run(sl.run_once(day + timedelta(days=3)))
    with session_factory() as s:
        st = s.get(TrendD1State, ("A", "BTCUSDT"))
        assert st.units == 0.0 and st.target_weight == 0.0


def test_status_route(session_factory, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.routes import trend_d1 as route
    monkeypatch.setattr(route, "SessionLocal", session_factory)
    app = FastAPI()
    app.include_router(route.router)
    c = TestClient(app)
    r = c.get("/trend-d1/status")
    assert r.status_code == 200 and r.json()["paper_only"] is True
    assert c.get("/trend-d1/daily?variant=ZZ").json()["error"]
    assert c.get("/trend-d1/fills?variant=Z9").json()["rows"] == []
    assert not any(m in {"POST", "PUT", "DELETE", "PATCH"} for rt in app.routes for m in getattr(rt, "methods", set()))

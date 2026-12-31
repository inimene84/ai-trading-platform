"""Log-only devil's-advocate review: flag, guards, cap, never-blocks, storage, report."""

import asyncio
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database.models import Base, DevilsAdvocateEvent, Trade
from backend.services import devils_advocate as da
from backend.services.signal_candidate_engine import (
    CandidateStatus,
    SignalCandidateEngine,
    TimingMode,
)

GOOD_JSON = '{"contra_case": "Entry is extended; news risk unaccounted for.", "risk_score": 72, "verdict": "caution"}'


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k in (
        "DEVILS_ADVOCATE_LOG_ONLY", "DEVILS_ADVOCATE_DAILY_CAP", "DEVILS_ADVOCATE_TIMEOUT_SECONDS",
        "DEVILS_ADVOCATE_MODEL", "DEVILS_ADVOCATE_COST_IN_PER_MTOK", "DEVILS_ADVOCATE_COST_OUT_PER_MTOK",
        "BINANCE_PAPER_PARALLEL", "TRADING_MODE", "CTRADER_ENV",
    ):
        monkeypatch.delenv(k, raising=False)
    da._reset_for_tests()
    yield
    da._reset_for_tests()


@pytest.fixture
def db(monkeypatch):
    """In-memory DB wired into the module's SessionLocal."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    monkeypatch.setattr("backend.database.connection.SessionLocal", Session)
    return Session


def _on(monkeypatch, *, paper=True, ctrader_demo=True):
    monkeypatch.setenv("DEVILS_ADVOCATE_LOG_ONLY", "true")
    monkeypatch.setattr(da, "paper_crypto_route_active", lambda: paper)
    monkeypatch.setattr(da, "ctrader_demo_active", lambda: ctrader_demo)


def _hook_kwargs(**over):
    kw = dict(
        symbol="BTCUSDT", direction="BUY", entry_price=100000.0, stop_loss=99000.0,
        take_profit=102000.0, quantity=0.01, strategy="combined", confidence=0.7,
        reason="trend up", order_id="ord-1",
    )
    kw.update(over)
    return kw


async def _drain():
    while da._tasks:
        await asyncio.gather(*list(da._tasks), return_exceptions=True)


def _rows(db):
    with db() as s:
        return s.query(DevilsAdvocateEvent).order_by(DevilsAdvocateEvent.id).all()


# ── flag + guards ────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_default_off_does_nothing(monkeypatch, db):
    called = AsyncMock(return_value=(GOOD_JSON, "auto/fast"))
    monkeypatch.setattr(da, "_call_llm", called)
    monkeypatch.setattr(da, "paper_crypto_route_active", lambda: True)
    assert da.review_binance_paper_entry(**_hook_kwargs()) is False
    await _drain()
    called.assert_not_called()
    assert _rows(db) == []


@pytest.mark.asyncio
async def test_live_binance_is_never_reviewed(monkeypatch, db):
    _on(monkeypatch, paper=False)
    called = AsyncMock(return_value=(GOOD_JSON, "auto/fast"))
    monkeypatch.setattr(da, "_call_llm", called)
    assert da.review_binance_paper_entry(**_hook_kwargs()) is False
    await _drain()
    called.assert_not_called()


@pytest.mark.asyncio
async def test_live_ctrader_account_is_never_reviewed(monkeypatch, db):
    _on(monkeypatch, ctrader_demo=False)
    called = AsyncMock(return_value=(GOOD_JSON, "auto/fast"))
    monkeypatch.setattr(da, "_call_llm", called)
    cand = {"id": "c1", "broker": "ctrader", "symbol": "EURUSD", "direction": "BUY",
            "entry_price": 1.085, "stop_loss": 1.082, "take_profit": 1.091}
    assert da.review_candidate_entry(cand, order_id="o1", quantity=0.01) is False
    await _drain()
    called.assert_not_called()


def test_paper_route_guard_uses_trading_mode(monkeypatch):
    monkeypatch.setenv("TRADING_MODE", "live")
    assert da.paper_crypto_route_active() is False            # live Binance
    monkeypatch.setenv("BINANCE_PAPER_PARALLEL", "true")
    assert da.paper_crypto_route_active() is True             # dual-broker: crypto -> paper book


def test_ctrader_demo_guard(monkeypatch):
    monkeypatch.setenv("CTRADER_ENV", "demo")
    assert da.ctrader_demo_active() is True
    monkeypatch.setenv("CTRADER_ENV", "live")
    monkeypatch.setenv("CTRADER_PAPER_MODE", "false")
    monkeypatch.setenv("CTRADER_LIVE_CONFIRM", "I_UNDERSTAND")
    assert da.ctrader_demo_active() is False


def test_no_event_loop_means_skip_not_block(monkeypatch):
    _on(monkeypatch)
    assert da.review_binance_paper_entry(**_hook_kwargs()) is False


def test_model_is_restricted_to_omniroute_presets(monkeypatch):
    assert da.model_preset() == "auto/fast"
    monkeypatch.setenv("DEVILS_ADVOCATE_MODEL", "claude-sonnet-5")
    assert da.model_preset() == "auto/fast"
    monkeypatch.setenv("DEVILS_ADVOCATE_MODEL", "auto/cheap")
    assert da.model_preset() == "auto/cheap"


# ── parsing ──────────────────────────────────────────────────────────────────
def test_parse_response_valid_and_fenced():
    p = da.parse_response(GOOD_JSON)
    assert p == {"verdict": "caution", "risk_score": 72, "contra_case": "Entry is extended; news risk unaccounted for."}
    fenced = "```json\n" + GOOD_JSON + "\n```"
    assert da.parse_response(fenced)["verdict"] == "caution"


@pytest.mark.parametrize("bad", [
    "not json",
    '{"contra_case": "x", "risk_score": 50, "verdict": "buy"}',
    '{"contra_case": "x", "risk_score": 150, "verdict": "take"}',
    '{"contra_case": "x", "risk_score": "high", "verdict": "take"}',
    '{"contra_case": "", "risk_score": 10, "verdict": "take"}',
    '[1, 2]',
])
def test_parse_response_rejects_bad(bad):
    assert da.parse_response(bad) is None


def test_prompt_has_the_trade_and_the_ask():
    ctx = da.build_context(
        symbol="eurusd", direction="buy", entry_price=1.085, stop_loss=1.082, take_profit=1.091,
        strategy="VIBE_MA20_60", features={"rsi": 55.0, "adx": 21.0, "secret_token": "nope"},
    )
    prompt = da.build_prompt(ctx)
    assert "EURUSD" in prompt and "VIBE_MA20_60" in prompt and "1.085" in prompt
    assert "strongest case against this trade" in prompt
    assert "secret_token" not in prompt and ctx["indicators"] == {"rsi": 55.0, "adx": 21.0}
    assert ctx["reward_to_risk"] == 2.0


# ── review flow + storage ────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_review_stores_row_and_links_trade(monkeypatch, db):
    _on(monkeypatch)
    monkeypatch.setenv("DEVILS_ADVOCATE_COST_IN_PER_MTOK", "1.0")
    monkeypatch.setattr(da, "_call_llm", AsyncMock(return_value=(GOOD_JSON, "auto/fast")))
    with db() as s:
        s.add(Trade(symbol="BTCUSDT", direction="BUY", quantity=0.01, entry_price=100000.0,
                    status="open", binance_order_id="ord-1"))
        s.commit()
        tid = s.query(Trade).first().id
    assert da.review_binance_paper_entry(**_hook_kwargs()) is True
    await _drain()
    (row,) = _rows(db)
    assert (row.status, row.verdict, row.risk_score) == ("ok", "caution", 72)
    assert row.trade_id == tid and row.route == "binance_paper" and row.mode == "paper"
    assert row.model == "auto/fast" and row.latency_ms is not None
    assert row.prompt_tokens > 0 and row.completion_tokens > 0 and row.cost_usd > 0
    assert row.risk_usd == pytest.approx(0.01 * 1000.0)
    assert row.contra_case.startswith("Entry is extended")


@pytest.mark.asyncio
async def test_unparseable_reply_is_logged_not_raised(monkeypatch, db):
    _on(monkeypatch)
    monkeypatch.setattr(da, "_call_llm", AsyncMock(return_value=("sure, go ahead!", "auto/fast")))
    assert da.review_binance_paper_entry(**_hook_kwargs()) is True
    await _drain()
    (row,) = _rows(db)
    assert row.status == "parse_error" and row.verdict is None


@pytest.mark.asyncio
async def test_llm_error_is_logged_and_ignored(monkeypatch, db):
    _on(monkeypatch)
    monkeypatch.setattr(da, "_call_llm", AsyncMock(side_effect=RuntimeError("provider down")))
    assert da.review_binance_paper_entry(**_hook_kwargs()) is True
    await _drain()
    (row,) = _rows(db)
    assert row.status == "error" and "provider down" in row.error


@pytest.mark.asyncio
async def test_llm_timeout_is_enforced(monkeypatch, db):
    _on(monkeypatch)
    monkeypatch.setenv("DEVILS_ADVOCATE_TIMEOUT_SECONDS", "0.5")

    async def hang(*_a, **_k):
        await asyncio.sleep(30)

    monkeypatch.setattr(da, "_call_llm", hang)
    t0 = time.monotonic()
    assert da.review_binance_paper_entry(**_hook_kwargs()) is True
    assert time.monotonic() - t0 < 0.2           # scheduling is instant
    await _drain()
    assert time.monotonic() - t0 < 5
    (row,) = _rows(db)
    assert row.status == "timeout"


@pytest.mark.asyncio
async def test_storage_failure_is_ignored(monkeypatch):
    _on(monkeypatch)
    monkeypatch.setattr(da, "_call_llm", AsyncMock(return_value=(GOOD_JSON, "auto/fast")))
    monkeypatch.setattr("backend.database.connection.SessionLocal", MagicMock(side_effect=RuntimeError("db gone")))
    assert da.review_binance_paper_entry(**_hook_kwargs()) is True
    await _drain()  # must not raise


# ── daily cap ────────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_daily_cap_in_process(monkeypatch, db):
    _on(monkeypatch)
    monkeypatch.setenv("DEVILS_ADVOCATE_DAILY_CAP", "2")
    called = AsyncMock(return_value=(GOOD_JSON, "auto/fast"))
    monkeypatch.setattr(da, "_call_llm", called)
    results = []
    for i in range(4):
        results.append(da.review_binance_paper_entry(**_hook_kwargs(order_id=f"o{i}")))
        await _drain()
    assert results == [True, True, False, False]
    assert called.await_count == 2 and len(_rows(db)) == 2


@pytest.mark.asyncio
async def test_daily_cap_survives_restart_via_db(monkeypatch, db):
    _on(monkeypatch)
    monkeypatch.setenv("DEVILS_ADVOCATE_DAILY_CAP", "3")
    with db() as s:
        for _ in range(3):
            s.add(DevilsAdvocateEvent(route="binance_paper", symbol="BTCUSDT", direction="BUY", status="ok",
                                      verdict="take", risk_score=10, contra_case="x"))
        s.commit()
    called = AsyncMock(return_value=(GOOD_JSON, "auto/fast"))
    monkeypatch.setattr(da, "_call_llm", called)
    da._reset_for_tests()                          # simulated process restart
    da.review_binance_paper_entry(**_hook_kwargs())
    await _drain()
    called.assert_not_called()
    assert len(_rows(db)) == 3


@pytest.mark.asyncio
async def test_cap_zero_disables_calls(monkeypatch, db):
    _on(monkeypatch)
    monkeypatch.setenv("DEVILS_ADVOCATE_DAILY_CAP", "0")
    assert da.review_binance_paper_entry(**_hook_kwargs()) is False


# ── the order is never blocked ───────────────────────────────────────────────
def _ready_fx_candidate(cid, now_ts):
    return {
        "id": cid, "symbol": "EURUSD", "broker": "ctrader", "strategy": "VIBE_MA20_60",
        "direction": "BUY", "entry_price": 1.0850, "stop_loss": 1.0820, "take_profit": 1.0910,
        "timing_mode": TimingMode.BAR_CLOSE, "status": CandidateStatus.READY,
        "earliest_exec_at": now_ts - 5, "latest_exec_at": now_ts + 600,
        "confidence": 0.8, "reason": "ma cross", "features": {"rsi": 55.0, "adx": 25.0},
        "sizing": {"lots": 0.01, "quantity": 0.01, "risk_usd": 5.0},
    }


async def _execute_ctrader(cid="fx-da"):
    engine = SignalCandidateEngine()
    engine.candidates.clear()
    now_ts = int(time.time())
    engine.candidates[cid] = _ready_fx_candidate(cid, now_ts)
    with patch("backend.services.sentry_state.is_trading_allowed", return_value=True), \
         patch.object(engine, "_ctrader_execution_slot_available", return_value=True), \
         patch.object(engine, "_open_ctrader_symbols", return_value=set()), \
         patch.object(engine, "_same_base_slots_available", return_value=True), \
         patch.object(engine, "_currency_exposure_slots_available", return_value=True), \
         patch.object(engine, "_has_open_position", return_value=False), \
         patch.object(engine, "_portfolio_risk_breach", return_value=None), \
         patch.object(engine, "_ctrader_invert_side_enabled", return_value=False), \
         patch.object(engine, "_calculate_size", return_value={"lots": 0.01, "quantity": 0.01, "risk_usd": 5.0}), \
         patch("backend.services.signal_candidate_engine.live_ctrader_orders_allowed", return_value=False), \
         patch("backend.services.signal_candidate_engine.ctrader_service.get_spread_pips", return_value=0.4), \
         patch("backend.services.signal_candidate_engine.ctrader_service.place_order",
               return_value={"status": "sent", "order_id": "oid-9"}) as place, \
         patch("backend.services.signal_candidate_engine.persist_ctrader_execution", return_value=1):
        t0 = time.monotonic()
        res = await engine.execute_candidate(cid, force=True)
        return res, place, time.monotonic() - t0


@pytest.mark.asyncio
async def test_ctrader_order_goes_through_when_llm_errors(monkeypatch, db):
    _on(monkeypatch)
    monkeypatch.setattr(da, "_call_llm", AsyncMock(side_effect=RuntimeError("boom")))
    res, place, _ = await _execute_ctrader()
    assert res["success"] is True and place.call_count == 1
    await _drain()
    (row,) = _rows(db)
    assert row.status == "error" and row.route == "ctrader_demo" and row.mode == "demo"
    assert row.signal_id == "fx-da" and row.order_id == "oid-9" and row.risk_usd == 5.0


@pytest.mark.asyncio
async def test_ctrader_order_goes_through_when_llm_hangs(monkeypatch, db):
    _on(monkeypatch)
    monkeypatch.setenv("DEVILS_ADVOCATE_TIMEOUT_SECONDS", "0.5")

    async def hang(*_a, **_k):
        await asyncio.sleep(30)

    monkeypatch.setattr(da, "_call_llm", hang)
    res, place, elapsed = await _execute_ctrader()
    assert res["success"] is True and place.call_count == 1
    assert elapsed < 0.4                            # the hang did not delay the order path
    await _drain()
    assert _rows(db)[0].status == "timeout"


@pytest.mark.asyncio
async def test_ctrader_order_unchanged_when_hook_itself_explodes(monkeypatch, db):
    _on(monkeypatch)
    monkeypatch.setattr(da, "build_context", MagicMock(side_effect=ValueError("bug")))
    res, place, _ = await _execute_ctrader()
    assert res["success"] is True and place.call_count == 1


@pytest.mark.asyncio
async def test_ctrader_flag_off_no_llm_call(monkeypatch, db):
    called = AsyncMock(return_value=(GOOD_JSON, "auto/fast"))
    monkeypatch.setattr(da, "_call_llm", called)
    res, place, _ = await _execute_ctrader()
    await _drain()
    assert res["success"] is True and place.call_count == 1
    called.assert_not_called()


# ── report ───────────────────────────────────────────────────────────────────
def _closed_trade(s, order_id, pnl, entry=100.0, sl=99.0, qty=1.0):
    t = Trade(symbol="BTCUSDT", direction="BUY", quantity=qty, entry_price=entry, stop_loss=sl,
              status="closed", pnl=pnl, binance_order_id=order_id)
    s.add(t)
    s.flush()
    return t.id


def test_report_by_verdict_and_correlation(db):
    with db() as s:
        # high score -> losers, low score -> winners  => negative score/R correlation
        specs = [("skip", 90, -1.0), ("skip", 80, -1.0), ("caution", 55, 0.5), ("caution", 50, -1.0),
                 ("take", 20, 2.0), ("take", 10, 1.0), ("take", 15, -1.0)]
        for i, (v, score, pnl) in enumerate(specs):
            tid = _closed_trade(s, f"o{i}", pnl)
            s.add(DevilsAdvocateEvent(route="binance_paper", symbol="BTCUSDT", direction="BUY", status="ok",
                                      verdict=v, risk_score=score, contra_case="x", trade_id=tid,
                                      risk_usd=1.0, latency_ms=1000.0, cost_usd=0.001))
        s.add(DevilsAdvocateEvent(route="binance_paper", symbol="BTCUSDT", direction="BUY", status="timeout"))
        s.add(DevilsAdvocateEvent(route="binance_paper", symbol="ETHUSDT", direction="BUY", status="ok",
                                  verdict="take", risk_score=5, contra_case="open trade"))  # not closed yet
        s.commit()
    rep = da.devils_advocate_report(days=7, db=db())
    by = {r["verdict"]: r for r in rep["by_verdict"]}
    assert by["skip"]["closed"] == 2 and by["skip"]["win_rate"] == 0.0 and by["skip"]["avg_r"] == -1.0
    assert by["skip"]["profit_factor"] is None or by["skip"]["profit_factor"] == 0.0
    assert by["take"]["reviews"] == 4 and by["take"]["closed"] == 3
    assert by["take"]["win_rate"] == pytest.approx(0.667, abs=1e-3)
    assert by["take"]["avg_r"] == pytest.approx(0.667, abs=1e-3)
    assert by["take"]["profit_factor"] == 3.0
    assert by["caution"]["profit_factor"] == 0.5
    assert rep["score_corr_r"] < -0.5 and rep["scored_trades"] == 7
    assert rep["status_counts"] == {"ok": 8, "timeout": 1}
    assert rep["calls_today"] == 9 and rep["daily_cap"] == 50
    import json
    json.dumps(rep)                                   # endpoint-safe (no inf/nan)


def test_report_empty(db):
    rep = da.devils_advocate_report(days=7, db=db())
    assert rep["events"] == 0 and rep["score_corr_r"] is None
    assert all(r["closed"] == 0 for r in rep["by_verdict"])


def test_report_endpoint_registered(db):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.routes import api_router

    app = FastAPI()
    app.include_router(api_router)
    client = TestClient(app)
    for path in ("/devils-advocate/report", "/api/devils-advocate/report"):
        r = client.get(path, params={"days": 7})
        assert r.status_code == 200, path
        assert r.json()["events"] == 0 and r.json()["daily_cap"] == 50


# ── table creation is additive ───────────────────────────────────────────────
def test_ensure_table_is_additive(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine, tables=[Trade.__table__])
    monkeypatch.setattr("backend.database.connection.engine", engine)
    da.ensure_table()
    da.ensure_table()  # idempotent
    from sqlalchemy import inspect

    assert "devils_advocate_events" in inspect(engine).get_table_names()
    assert "trades" in inspect(engine).get_table_names()


# ── Binance paper path through the real trading loop ─────────────────────────
async def _run_loop_entry(monkeypatch, db, *, order_ok=True):
    """Drive TradingLoopService._process_symbol_inner through one paper BUY."""
    from backend.services import trading_loop as tl
    from backend.services.decision_engine import Decision

    loop = tl.TradingLoopService()
    decision = Decision(action="BUY", symbol="BTCUSDT", quantity=0.01, entry_price=100000.0,
                        stop_loss=99000.0, take_profit=102000.0, confidence=0.75, reasoning="trend up")
    engine = MagicMock()
    engine.evaluate_symbol = AsyncMock(return_value=decision)
    engine.last_evaluation = {"reason": "ok"}
    order = SimpleNamespace(success=order_ok, order_id="paper-1", filled_price=100000.0, filled_qty=0.01,
                            message="ok", mode="paper")
    ut = MagicMock()
    ut.place_order.return_value = order
    bars = [{"close": 100000.0}] * 60
    loop._cycle_positions = []
    loop._open_count = 0
    loop._total_open_count = 0
    loop._entries_blocked = False
    loop._fetch_bars = AsyncMock(return_value=bars)
    loop._is_market_open = lambda _s: True
    loop._should_evaluate_bar = lambda _s, _b: True
    loop._apply_portfolio_risk_manager = lambda **_k: (False, None, "")
    with patch.object(tl, "DecisionEngine", return_value=engine), \
         patch.object(tl, "UnifiedTrading", return_value=ut), \
         patch.object(tl, "influx", MagicMock(write_signal=AsyncMock(), write_trade=AsyncMock(),
                                              write_agent_state=AsyncMock())), \
         patch.object(loop, "_binance_order_session_id", return_value="binance_paper"):
        t0 = time.monotonic()
        res = await loop._process_symbol_inner("BTCUSDT", 0.5, 0.5, 5)
        return res, ut, time.monotonic() - t0


@pytest.mark.asyncio
async def test_binance_paper_entry_reviewed_after_fill(monkeypatch, db):
    _on(monkeypatch)
    monkeypatch.setattr(da, "_call_llm", AsyncMock(return_value=(GOOD_JSON, "auto/fast")))
    res, ut, _ = await _run_loop_entry(monkeypatch, db)
    assert res["trades"] == 1 and ut.place_order.call_count == 1
    await _drain()
    (row,) = _rows(db)
    assert row.status == "ok" and row.symbol == "BTCUSDT" and row.order_id == "paper-1"
    assert row.trade_id is not None and row.strategy


@pytest.mark.asyncio
async def test_binance_paper_order_goes_through_when_llm_errors(monkeypatch, db):
    _on(monkeypatch)
    monkeypatch.setattr(da, "_call_llm", AsyncMock(side_effect=RuntimeError("boom")))
    res, ut, _ = await _run_loop_entry(monkeypatch, db)
    assert res["trades"] == 1 and ut.place_order.call_count == 1
    await _drain()
    assert _rows(db)[0].status == "error"


@pytest.mark.asyncio
async def test_binance_paper_order_not_delayed_by_llm_hang(monkeypatch, db):
    _on(monkeypatch)
    monkeypatch.setenv("DEVILS_ADVOCATE_TIMEOUT_SECONDS", "0.5")

    async def hang(*_a, **_k):
        await asyncio.sleep(30)

    monkeypatch.setattr(da, "_call_llm", hang)
    res, ut, elapsed = await _run_loop_entry(monkeypatch, db)
    assert res["trades"] == 1 and ut.place_order.call_count == 1
    assert elapsed < 0.4
    await _drain()
    assert _rows(db)[0].status == "timeout"


@pytest.mark.asyncio
async def test_binance_failed_order_is_not_reviewed(monkeypatch, db):
    _on(monkeypatch)
    called = AsyncMock(return_value=(GOOD_JSON, "auto/fast"))
    monkeypatch.setattr(da, "_call_llm", called)
    res, ut, _ = await _run_loop_entry(monkeypatch, db, order_ok=False)
    await _drain()
    assert res["trades"] == 0
    called.assert_not_called()


def test_timeout_default_exceeds_omniroute_latency(monkeypatch):
    monkeypatch.delenv("DEVILS_ADVOCATE_TIMEOUT_SECONDS", raising=False)
    assert da.timeout_seconds() == 30.0
    monkeypatch.setenv("DEVILS_ADVOCATE_TIMEOUT_SECONDS", "999")
    assert da.timeout_seconds() == 45.0

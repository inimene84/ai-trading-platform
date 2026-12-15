"""One cTrader position per instrument: concurrent ETHUSD/ETHUSDT executes dispatch once."""
import asyncio
from unittest.mock import patch

import pytest

from backend.services.signal_candidate_engine import SignalCandidateEngine


def _cand(cid, sym):
    return {"id": cid, "symbol": sym, "broker": "ctrader", "direction": "SELL", "strategy": "S"}


@pytest.fixture
def engine(monkeypatch):
    monkeypatch.setenv("CTRADER_DISPATCH_GUARD_SEC", "90")
    eng = SignalCandidateEngine()
    eng.execution_config["one_position_per_symbol"] = True
    eng._recent_dispatch = {}
    eng._exec_locks = {}
    return eng


def test_instrument_key_merges_crypto_aliases():
    k = SignalCandidateEngine._ctrader_instrument_key
    assert k("ETHUSD") == k("ETHUSDT") == k("ETHUSDC") == "ETHUSD"
    assert k("EURUSD") == "EURUSD"


@pytest.mark.asyncio
async def test_concurrent_alias_candidates_dispatch_once(engine):
    engine.candidates["a"] = _cand("a", "ETHUSD")
    engine.candidates["b"] = _cand("b", "ETHUSDT")
    calls = []

    async def fake_impl(cid, force=False):
        calls.append(cid)
        await asyncio.sleep(0.05)  # broker round trip; the other call must wait
        return {"success": True, "candidate_id": cid}

    with patch.object(engine, "_execute_candidate_impl", side_effect=fake_impl), \
         patch.object(engine, "_open_ctrader_symbols", return_value=set()):
        r1, r2 = await asyncio.gather(engine.execute_candidate("a"), engine.execute_candidate("b"))
    assert len(calls) == 1
    assert sorted([bool(r1.get("success")), bool(r2.get("success"))]) == [False, True]
    skipped = r1 if not r1.get("success") else r2
    assert skipped["skipped"] and "DUPLICATE_GUARD" in skipped["error"]


@pytest.mark.asyncio
async def test_same_candidate_twice_concurrently_dispatch_once(engine):
    engine.candidates["a"] = _cand("a", "ETHUSD")
    calls = []

    async def fake_impl(cid, force=False):
        calls.append(cid)
        await asyncio.sleep(0.02)
        return {"success": True}

    with patch.object(engine, "_execute_candidate_impl", side_effect=fake_impl), \
         patch.object(engine, "_open_ctrader_symbols", return_value=set()):
        await asyncio.gather(engine.execute_candidate("a"), engine.execute_candidate("a"))
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_open_alias_position_blocks(engine):
    engine.candidates["b"] = _cand("b", "ETHUSDT")

    async def fake_impl(cid, force=False):
        raise AssertionError("must not dispatch")

    with patch.object(engine, "_execute_candidate_impl", side_effect=fake_impl), \
         patch.object(engine, "_open_ctrader_symbols", return_value={"ETHUSD"}):
        res = await engine.execute_candidate("b")
    assert res["skipped"] and "ETHUSD" in res["error"]


@pytest.mark.asyncio
async def test_failed_dispatch_does_not_arm_guard(engine):
    engine.candidates["a"] = _cand("a", "EURUSD")
    engine.candidates["b"] = _cand("b", "EURUSD")
    calls = []

    async def fake_impl(cid, force=False):
        calls.append(cid)
        return {"success": False, "error": "MARKET_CLOSED"}

    with patch.object(engine, "_execute_candidate_impl", side_effect=fake_impl), \
         patch.object(engine, "_open_ctrader_symbols", return_value=set()):
        await engine.execute_candidate("a")
        await engine.execute_candidate("b")
    assert calls == ["a", "b"]


@pytest.mark.asyncio
async def test_different_instruments_not_serialized_by_guard(engine):
    engine.candidates["a"] = _cand("a", "EURUSD")
    engine.candidates["b"] = _cand("b", "BTCUSD")
    calls = []

    async def fake_impl(cid, force=False):
        calls.append(cid)
        return {"success": True}

    with patch.object(engine, "_execute_candidate_impl", side_effect=fake_impl), \
         patch.object(engine, "_open_ctrader_symbols", return_value=set()):
        await asyncio.gather(engine.execute_candidate("a"), engine.execute_candidate("b"))
    assert sorted(calls) == ["a", "b"]


"""Unit tests for 2027-01-01 entry unblock fixes (Kelly stale fallback, HTF disagreement 0.5x, hedging dup guard, HTF-before-Kelly ordering)."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


def _make_bars(start: float, step: float, count: int):
    return [
        {
            "open": start + i * step,
            "high": start + i * step + 1.0,
            "low": start + i * step - 1.0,
            "close": start + i * step,
            "volume": 100.0,
        }
        for i in range(count)
    ]


def test_jesse_ml_staleness_reason_detects_expired_and_stale_candles():
    from backend.services.decision_engine import jesse_ml_staleness_reason

    assert jesse_ml_staleness_reason({"model_expired": True}) == "model_expired"
    assert jesse_ml_staleness_reason({"model_metadata": {"model_expired": True}}) == "model_expired"
    reason = jesse_ml_staleness_reason({"model_expired": False, "candle_age_hours": 5.5})
    assert reason is not None and "candles_stale" in reason
    now = time.time()
    old_ms = int((now - 4 * 3600) * 1000)
    reason2 = jesse_ml_staleness_reason({"model_expired": False, "latest_candle_ts": old_ms}, now_ts=now)
    assert reason2 is not None and "candles_stale" in reason2
    fresh_ms = int((now - 1800) * 1000)
    assert (
        jesse_ml_staleness_reason(
            {"model_expired": False, "latest_candle_ts": fresh_ms, "candle_age_hours": 0.5},
            now_ts=now,
        )
        is None
    )


def test_combined_htf_gate_blocks_both_oppose_allows_disagreement_half_size_and_fail_closed_missing(monkeypatch):
    monkeypatch.setenv("COMBINED_HTF_TREND_GATE", "true")
    monkeypatch.setenv("COMBINED_HTF_TREND_GATE_ENABLED", "true")
    from backend.services.trading_loop import evaluate_combined_htf_trend_gate

    h1_up = _make_bars(100.0, 0.1, 600)
    h1_down = _make_bars(100.0, -0.06, 600)
    d1_down = _make_bars(200.0, -0.4, 250)
    d1_up = _make_bars(50.0, 0.4, 250)

    async def klines_disagree(sym, interval="1h", limit=600):
        return h1_up if interval == "1h" else d1_down

    with patch("backend.services.binance_market_data.binance_market_data.get_klines", side_effect=klines_disagree):
        blk_buy, mult_buy, _ = asyncio.run(evaluate_combined_htf_trend_gate("BTCUSDC", "BUY", cache={}))
        blk_sell, mult_sell, _ = asyncio.run(evaluate_combined_htf_trend_gate("BTCUSDC", "SELL", cache={}))
    assert blk_buy is None and mult_buy == 0.5
    assert blk_sell is None and mult_sell == 0.5

    async def klines_both_down(sym, interval="1h", limit=600):
        return h1_down if interval == "1h" else d1_down

    with patch("backend.services.binance_market_data.binance_market_data.get_klines", side_effect=klines_both_down):
        blk_buy, mult_buy, _ = asyncio.run(evaluate_combined_htf_trend_gate("BTCUSDC", "BUY", cache={}))
        blk_sell, mult_sell, _ = asyncio.run(evaluate_combined_htf_trend_gate("BTCUSDC", "SELL", cache={}))
    assert blk_buy is not None and "BUY blocked" in blk_buy and mult_buy == 0.0
    assert blk_sell is None and mult_sell == 1.0

    async def klines_both_up(sym, interval="1h", limit=600):
        return h1_up if interval == "1h" else d1_up

    with patch("backend.services.binance_market_data.binance_market_data.get_klines", side_effect=klines_both_up):
        blk_sell, mult_sell, _ = asyncio.run(evaluate_combined_htf_trend_gate("BTCUSDC", "SELL", cache={}))
        blk_buy, mult_buy, _ = asyncio.run(evaluate_combined_htf_trend_gate("BTCUSDC", "BUY", cache={}))
    assert blk_sell is not None and "SELL blocked" in blk_sell and mult_sell == 0.0
    assert blk_buy is None and mult_buy == 1.0

    async def klines_missing(sym, interval="1h", limit=600):
        return [] if interval == "1h" else d1_down

    with patch("backend.services.binance_market_data.binance_market_data.get_klines", side_effect=klines_missing):
        blk_miss, mult_miss, _ = asyncio.run(evaluate_combined_htf_trend_gate("BTCUSDC", "BUY", cache={}))
    assert blk_miss is not None and "fail-closed" in blk_miss and mult_miss == 0.0


def test_ctrader_dup_guard_hedging_allows_opposite_blocks_same():
    from backend.services.signal_candidate_engine import SignalCandidateEngine

    eng = SignalCandidateEngine()
    open_pos = [{"symbol": "ETHUSD", "side": "SELL", "volume": 0.01}]

    with patch("backend.services.signal_candidate_engine.ctrader_service") as mock_ct:
        mock_ct.is_hedging_account.return_value = True
        mock_ct.get_positions.return_value = open_pos

        res_buy = eng._ctrader_instrument_guard({"symbol": "ETHUSDT", "direction": "BUY"}, "ctrader:ETHUSD")
        assert res_buy is None

        res_sell = eng._ctrader_instrument_guard({"symbol": "ETHUSDT", "direction": "SELL"}, "ctrader:ETHUSD")
        assert res_sell is not None and "SELL" in res_sell

        mock_ct.is_hedging_account.return_value = False
        with patch.object(eng, "_open_ctrader_symbols", return_value={"ETHUSD"}):
            res_net = eng._ctrader_instrument_guard({"symbol": "ETHUSDT", "direction": "BUY"}, "ctrader:ETHUSD")
            assert res_net is not None and "ETHUSD" in res_net


def test_ctrader_service_is_hedging_account_flag():
    from backend.services.ctrader_service import CTraderService

    svc = CTraderService()
    assert svc.is_hedging_account() is False
    svc._account_type = "HEDGED"
    assert svc.is_hedging_account() is True
    svc._account_type = "NETTED"
    assert svc.is_hedging_account() is False


def _make_engine():
    from backend.services.decision_engine import DecisionEngine
    from backend.services.risk_config import RiskConfig

    cfg = RiskConfig(min_signal_strength=0.5, enable_jesse_ml=True, kelly_zero_policy="skip", use_risk_reviewer_llm=False)
    eng = DecisionEngine(cfg)
    eng.enable_kronos = False
    eng.enable_jesse_ml = True
    eng.promotion_state = None
    eng.enable_risk_reviewer = False
    eng.risk_reviewer = None
    return eng


def test_htf_gate_runs_before_jesse_ml_kelly(monkeypatch):
    monkeypatch.setenv("COMBINED_HTF_TREND_GATE", "true")
    monkeypatch.setenv("COMBINED_HTF_TREND_GATE_ENABLED", "true")
    eng = _make_engine()
    fake_sig = SimpleNamespace(signal="BUY", confidence=0.85, reason="test", metadata={})
    fake_regime = SimpleNamespace(
        regime="TRENDING",
        confidence=0.8,
        adx=30.0,
        bb_width=0.02,
        atr_pct=0.005,
        volume_surge=1.1,
        weights=lambda: {"trend_following": 1.0},
    )
    jesse_mock = AsyncMock(return_value={"status": "success", "kelly": {"size_multiplier": 0.0}})
    htf_mock = AsyncMock(return_value=("HTF trend gate: BUY blocked (both H1 and D1 oppose)", 0.0, "both_oppose"))

    with (
        patch.object(eng.regime_detector, "detect", return_value=fake_regime),
        patch.object(eng.strategy, "generate_signal", return_value=fake_sig),
        patch("backend.services.trading_loop.evaluate_combined_htf_trend_gate", side_effect=htf_mock),
        patch("backend.services.jesse_bridge.jesse_bridge.get_ml_prediction", side_effect=jesse_mock),
    ):
        dec = asyncio.run(eng._evaluate_symbol_internal("BTCUSDC", _make_bars(50000.0, 10.0, 100), None, 0, [], False, 0.0))

    assert dec is None
    assert "HTF trend gate" in eng.last_evaluation.get("reason", "")
    assert jesse_mock.call_count == 0


def test_stale_jesse_ml_falls_back_to_strategy_confidence_while_fresh_kelly_zero_skips(monkeypatch):
    monkeypatch.setenv("COMBINED_HTF_TREND_GATE", "true")
    monkeypatch.setenv("COMBINED_HTF_TREND_GATE_ENABLED", "true")
    monkeypatch.setenv("AI_RISK_REVIEWER_ENABLED", "false")
    monkeypatch.setenv("ENABLE_RISK_REVIEWER", "false")
    fake_sig = SimpleNamespace(signal="BUY", confidence=0.80, reason="test", metadata={}, entry_price=50990.0, stop_loss=49500.0, take_profit=54500.0, strategy="test")
    fake_regime = SimpleNamespace(
        regime="TRENDING",
        confidence=0.8,
        adx=30.0,
        bb_width=0.02,
        atr_pct=0.005,
        volume_surge=1.1,
        weights=lambda: {"trend_following": 1.0},
    )
    htf_disagree = AsyncMock(return_value=(None, 0.5, "HTF disagreement (0.5x)"))

    # Case 1: Stale Jesse ML with Kelly=0 -> fallback to strategy confidence -> decision emitted
    eng_stale = _make_engine()
    stale_ml = AsyncMock(
        return_value={
            "status": "success",
            "signal": "HOLD",
            "confidence": 0.5,
            "model_expired": False,
            "candle_age_hours": 1680.0,
            "kelly": {"size_multiplier": 0.0, "win_prob": 0.45},
        }
    )
    with (
        patch.object(eng_stale.regime_detector, "detect", return_value=fake_regime),
        patch.object(eng_stale.strategy, "generate_signal", return_value=fake_sig),
        patch("backend.services.trading_loop.evaluate_combined_htf_trend_gate", side_effect=htf_disagree),
        patch("backend.services.jesse_bridge.jesse_bridge.get_ml_prediction", side_effect=stale_ml),
    ):
        dec = asyncio.run(
            eng_stale._evaluate_symbol_internal("BTCUSDC", _make_bars(50000.0, 10.0, 100), None, 0, [], False, 0.0)
        )
    assert dec is not None
    assert dec.action == "BUY"
    assert getattr(fake_sig, "htf_size_multiplier", None) == 0.5
    assert getattr(fake_sig, "strategy_conf_fallback", False) is True

    # Case 2: Fresh Jesse ML with Kelly=0 -> KELLY_ZERO_POLICY=skip still blocks
    eng_fresh = _make_engine()
    fresh_ml = AsyncMock(
        return_value={
            "status": "success",
            "signal": "HOLD",
            "confidence": 0.5,
            "model_expired": False,
            "candle_age_hours": 0.2,
            "kelly": {"size_multiplier": 0.0, "win_prob": 0.45},
        }
    )
    with (
        patch.object(eng_fresh.regime_detector, "detect", return_value=fake_regime),
        patch.object(eng_fresh.strategy, "generate_signal", return_value=fake_sig),
        patch("backend.services.trading_loop.evaluate_combined_htf_trend_gate", side_effect=htf_disagree),
        patch("backend.services.jesse_bridge.jesse_bridge.get_ml_prediction", side_effect=fresh_ml),
    ):
        dec2 = asyncio.run(
            eng_fresh._evaluate_symbol_internal("BTCUSDC", _make_bars(50000.0, 10.0, 100), None, 0, [], False, 0.0)
        )
    assert dec2 is None
    assert "Kelly 0" in eng_fresh.last_evaluation.get("reason", "")
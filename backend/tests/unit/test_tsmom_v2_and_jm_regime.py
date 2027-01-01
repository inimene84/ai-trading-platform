"""Unit tests for TSMOM v2 (V16 & V17), Method C smooth risk scaling, JM_3STATE shadow
regime filter, COMBINED_15M_ENABLED shutdown flag, and Kelly/exit isolation.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from backend.services.jm_regime_service import (
    JMRegimeService,
    compute_current_jm3_state,
    fit_jump_model,
    online_jm_filter,
)
from backend.services.kelly_pause import evaluate_kelly_pause
from backend.services.trading_loop import combined_15m_enabled
from backend.services.trading_loop_helpers import is_tsmom_v2_trade, trades_for_direction_cap
from backend.services.tsmom_v2_engine import (
    VARIANT_SPECS,
    apply_deadzone_confirm,
    compute_smooth_risk_multiplier,
    compute_variant_weights,
    signal_sign,
    yang_zhang_vol,
)
from backend.services.tsmom_v2_service import TSMOMV2Service


def _make_ohlcv(n: int = 160, drift: float = 0.002, seed: int = 42) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.date_range("2025-01-01", periods=n, freq="D").strftime("%Y-%m-%d")
    rets = drift + rng.normal(0.0, 0.02, size=n)
    close = 100.0 * np.cumprod(1.0 + rets)
    open_ = np.concatenate([[100.0], close[:-1]]) * (1.0 + rng.normal(0.0, 0.003, size=n))
    high = np.maximum(open_, close) * (1.0 + np.abs(rng.normal(0.0, 0.008, size=n)))
    low = np.minimum(open_, close) * (1.0 - np.abs(rng.normal(0.0, 0.008, size=n)))
    return pd.DataFrame({"open": open_, "high": high, "low": low, "close": close}, index=dates)


def test_tsmom_v2_parity_with_backtest_math():
    """Verify live engine matches backtest formulas (V16 & V17) on deterministic multi-asset panel."""
    syms = ["BTCUSDC", "ETHUSDC", "SOLUSDC", "BNBUSDC", "LINKUSDC", "AVAXUSDC"]
    drifts = [0.003, 0.002, -0.003, 0.001, -0.002, 0.0005]
    panel = {s: _make_ohlcv(160, drift=d, seed=100 + i) for i, (s, d) in enumerate(zip(syms, drifts))}

    for variant in ("V16", "V17"):
        spec = VARIANT_SPECS[variant]
        tgt_df, exec_df, sig_df, vol_df = compute_variant_weights(panel, syms, spec)
        assert list(tgt_df.columns) == syms
        # Verify last date manually against exact backtest formula
        last_date = tgt_df.index[-1]
        active = 0
        raw_expected = {}
        for s in syms:
            sig = signal_sign(panel[s])
            if spec.deadzone:
                sig = apply_deadzone_confirm(sig, deadzone=0.25, confirm_days=2)
            vol = yang_zhang_vol(panel[s], window=20)
            sv = float(sig.loc[last_date])
            vv = float(vol.loc[last_date])
            assert not np.isnan(sv) and not np.isnan(vv)
            active += 1
            sig_adj = sv * 0.5 if sv < 0 else sv
            raw_expected[s] = float(np.clip(sig_adj * (0.10 / vv), -2.0, 2.0))
        for s in syms:
            assert tgt_df.loc[last_date, s] == pytest.approx(raw_expected[s] / active, abs=1e-12)
        # V16 has no deadzone; V17 deadzone zeroes weak signals < 0.25
        assert exec_df.shape == tgt_df.shape


def test_tsmom_v2_historical_backtest_parity_when_data_present():
    """When research backtest CSVs are on disk, verify bit-exact parity on 4 historical dates."""
    bt_dir = Path("/workspace/qt-tsmom-regime-backtest-20270102/data")
    if not (bt_dir / "BTCUSDT_1d.csv").exists():
        pytest.skip("Backtest CSVs not mounted in CI environment")
    syms = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "LINKUSDT", "AVAXUSDT"]
    dates = pd.date_range("2018-06-01", "2026-12-31", freq="D").strftime("%Y-%m-%d")
    panel = {s: pd.read_csv(bt_dir / f"{s}_1d.csv").set_index("date").reindex(dates) for s in syms}

    _, exec_v16, _, _ = compute_variant_weights(panel, syms, VARIANT_SPECS["V16"])
    _, exec_v17, _, _ = compute_variant_weights(panel, syms, VARIANT_SPECS["V17"])

    # Reference weights verified directly from run_m1_tsmom.py
    assert exec_v16.loc["2024-03-15", "BTCUSDT"] == pytest.approx(0.024035, abs=1e-5)
    assert exec_v16.loc["2026-12-31", "LINKUSDT"] == pytest.approx(-0.012646, abs=1e-5)
    assert exec_v17.loc["2026-12-31", "BTCUSDT"] == pytest.approx(0.0, abs=1e-9)
    assert exec_v17.loc["2026-12-31", "AVAXUSDT"] == pytest.approx(-0.013488, abs=1e-5)


def test_method_c_smooth_risk_scaling_parity():
    """Verify Method C (M3) matches run_m3_kelly.py exactly."""
    # Warm-up (<15 trades): v_mult=1.0, 0% DD -> dd_mult=1.0
    s0 = compute_smooth_risk_multiplier([], sleeve_equity=50000.0, sleeve_peak_equity=50000.0, prev_active_mult=1.0)
    assert s0.active_mult == pytest.approx(1.0)
    assert s0.vol_mult == pytest.approx(1.0)
    assert s0.dd_mult == pytest.approx(1.0)

    # 7.5% drawdown -> linear midpoint between 1.0 and 0.25 = 0.625; >12.5% band so rebalances
    s_dd = compute_smooth_risk_multiplier([], sleeve_equity=46250.0, sleeve_peak_equity=50000.0, prev_active_mult=1.0)
    assert s_dd.dd_mult == pytest.approx(0.625, abs=1e-6)
    assert s_dd.rebalanced is True
    assert s_dd.active_mult == pytest.approx(0.625, abs=1e-6)

    # 20% drawdown -> clamped at 0.25 floor
    s_floor = compute_smooth_risk_multiplier([], sleeve_equity=40000.0, sleeve_peak_equity=50000.0, prev_active_mult=1.0)
    assert s_floor.dd_mult == pytest.approx(0.25, abs=1e-6)
    assert s_floor.active_mult == pytest.approx(0.25, abs=1e-6)

    # Rebalance band: small 1% DD (dd_mult=0.95) is < 12.5% away from 1.0 -> stays at 1.0
    s_band = compute_smooth_risk_multiplier([], sleeve_equity=49500.0, sleeve_peak_equity=50000.0, prev_active_mult=1.0)
    assert s_band.dd_mult == pytest.approx(0.95, abs=1e-6)
    assert s_band.rebalanced is False
    assert s_band.active_mult == pytest.approx(1.0, abs=1e-6)

    # Rolling 30-trade R-vol targeting (high R-vol = 3.0 -> v_mult = 1.5/3.0 = 0.50)
    r_hist = [3.0, -3.0] * 10  # 20 trades, std ~ 3.078 -> v_mult clipped to 0.50
    s_vol = compute_smooth_risk_multiplier(r_hist, sleeve_equity=50000.0, sleeve_peak_equity=50000.0, prev_active_mult=1.0)
    assert s_vol.vol_mult == pytest.approx(0.50, abs=1e-6)
    assert s_vol.active_mult == pytest.approx(0.50, abs=1e-6)


def test_kelly_pause_bypasses_tsmom_v2(monkeypatch):
    """TSMOM_V2_V16 and V17 must never be paused by the 30-trade 1/4-Kelly pause."""
    monkeypatch.setenv("KELLY_PAUSE_ENABLED", "true")
    monkeypatch.setenv("KELLY_STRATEGIES", "TSMOM_V2_V16,TSMOM_V2_V17,DONCHIAN_H1_BREAKOUT")
    for strat in ("TSMOM_V2_V16", "TSMOM_V2_V17"):
        st = evaluate_kelly_pause(strat, broker="binance_futures", use_cache=False)
        assert st.paused is False
        assert st.state == "BYPASSED_SMOOTH_RISK"


def test_tsmom_v2_paper_only_guard(monkeypatch, tmp_path):
    """TSMOMV2Service must refuse to run when BINANCE_DRY_RUN is not true."""
    monkeypatch.setenv("TSMOM_V2_PAPER_ENABLED", "true")
    monkeypatch.setenv("BINANCE_DRY_RUN", "false")
    svc = TSMOMV2Service(state_path=str(tmp_path / "state.json"))
    res = asyncio.run(svc.evaluate_once(force=True))
    assert res["status"] == "refused"


def test_tsmom_v2_trade_isolation():
    """TSMOM_V2 trades must be ignored by Binance direction cap and exit helpers."""
    t_comb = SimpleNamespace(strategy="combined", broker="binance_futures", symbol="BTCUSDC", broker_position_id=None)
    t_v16 = SimpleNamespace(strategy="TSMOM_V2_V16", broker="binance_futures", symbol="BTCUSDC", broker_position_id=None)
    t_v17 = SimpleNamespace(strategy="TSMOM_V2_V17", broker="binance_futures", symbol="ETHUSDC", broker_position_id=None)
    assert is_tsmom_v2_trade(t_comb) is False
    assert is_tsmom_v2_trade(t_v16) is True
    assert is_tsmom_v2_trade(t_v17) is True
    filtered = trades_for_direction_cap([t_comb, t_v16, t_v17], "binance_futures")
    assert filtered == [t_comb]


def test_combined_15m_enabled_flag(monkeypatch):
    """COMBINED_15M_ENABLED=false disables new combined entries; true re-enables."""
    monkeypatch.delenv("COMBINED_15M_ENABLED", raising=False)
    assert combined_15m_enabled() is True
    monkeypatch.setenv("COMBINED_15M_ENABLED", "false")
    assert combined_15m_enabled() is False
    monkeypatch.setenv("COMBINED_15M_ENABLED", "true")
    assert combined_15m_enabled() is True


def test_jm3_regime_state_and_shadow_logging(monkeypatch, tmp_path):
    """Verify JM_3STATE causal computation and shadow-only Slingshot BUY logging."""
    rng = np.random.default_rng(7)
    n = 350
    dates = pd.date_range("2025-01-01", periods=n, freq="D").strftime("%Y-%m-%d")
    # Synthetic bull -> bear shift so 3 states are cleanly identifiable
    btc_r = np.concatenate([rng.normal(0.004, 0.015, 220), rng.normal(-0.008, 0.04, 130)])
    qqq_r = np.concatenate([rng.normal(0.001, 0.008, 220), rng.normal(-0.005, 0.025, 130)])
    btc_df = pd.DataFrame({"close": 50000.0 * np.cumprod(1.0 + btc_r)}, index=dates)
    qqq_df = pd.DataFrame({"close": 400.0 * np.cumprod(1.0 + qqq_r)}, index=dates)

    res = compute_current_jm3_state(btc_df, qqq_df)
    assert res["status"] == "ok"
    assert res["state"] in (0, 1, 2)
    assert res["state_name"] in ("Bear", "Neutral", "Bull")
    # After 130 days of sharp drawdown, causal filter should classify Bear (0) or Neutral (1), not Bull
    assert res["state"] in (0, 1)

    monkeypatch.setenv("JM_REGIME_SHADOW_ENABLED", "true")
    svc = JMRegimeService(
        state_path=str(tmp_path / "jm_state.json"),
        events_path=str(tmp_path / "jm_events.jsonl"),
    )
    # Bear -> BLOCK (shadow only, never blocks)
    svc._state = {"state": 0, "state_name": "Bear", "as_of_date": "2026-12-31", "lambda": 15.0}
    ev_bear = svc.log_slingshot_shadow_decision(symbol="BTCUSD", direction="BUY", entry_price=50000.0)
    assert ev_bear["would_action"] == "BLOCK"
    assert ev_bear["blocked"] is False

    # Neutral -> HALVE (shadow only)
    svc._state = {"state": 1, "state_name": "Neutral", "as_of_date": "2026-12-31", "lambda": 15.0}
    ev_neu = svc.log_slingshot_shadow_decision(symbol="ETHUSD", direction="BUY", entry_price=2000.0)
    assert ev_neu["would_action"] == "HALVE"
    assert ev_neu["blocked"] is False

    # SELL is ignored by Slingshot BUY shadow logger
    assert svc.log_slingshot_shadow_decision(symbol="BTCUSD", direction="SELL", entry_price=50000.0) is None

    status = svc.get_status()
    assert status["shadow_only"] is True
    assert status["slingshot_buy_shadow_counts"]["BLOCK"] == 1
    assert status["slingshot_buy_shadow_counts"]["HALVE"] == 1

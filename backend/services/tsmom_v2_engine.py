"""TSMOM v2 (V16 & V17) pure calculation engine + Method C smooth risk scaling.

Exact parity with:
  - /workspace/qt-tsmom-regime-backtest-20270102/run_m1_tsmom.py (M1: V16 & V17)
  - /workspace/qt-combined-kelly-backtest-20270102/run_m3_kelly.py (M3: Method C)

Strictly causal, zero I/O.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

ANN_DAYS: float = 365.0
DEFAULT_LOOKBACKS: Tuple[int, ...] = (10, 20, 30, 60, 90)
DEFAULT_YZ_WINDOW: int = 20
DEFAULT_TARGET_VOL: float = 0.10
DEFAULT_MAX_LEV: float = 2.0
DEFAULT_TURNOVER_BUF: float = 0.20
DEFAULT_SHORT_MULT: float = 0.50
DEFAULT_DEADZONE: float = 0.25
DEFAULT_CONFIRM_DAYS: int = 2

# Canonical 6-symbol universe (Binance USDC perpetuals; USDT fallback supported)
TSMOM_V2_BASE_ASSETS: Tuple[str, ...] = ("BTC", "ETH", "SOL", "BNB", "LINK", "AVAX")
TSMOM_V2_USDC_SYMBOLS: Tuple[str, ...] = (
    "BTCUSDC",
    "ETHUSDC",
    "SOLUSDC",
    "BNBUSDC",
    "LINKUSDC",
    "AVAXUSDC",
)
TSMOM_V2_USDT_SYMBOLS: Tuple[str, ...] = (
    "BTCUSDT",
    "ETHUSDT",
    "SOLUSDT",
    "BNBUSDT",
    "LINKUSDT",
    "AVAXUSDT",
)

# Minimum notionals on Binance Futures (USD)
DEFAULT_MIN_NOTIONALS: Dict[str, float] = {
    "BTCUSDC": 100.0,
    "BTCUSDT": 100.0,
    "ETHUSDC": 20.0,
    "ETHUSDT": 20.0,
    "SOLUSDC": 20.0,
    "SOLUSDT": 20.0,
    "BNBUSDC": 20.0,
    "BNBUSDT": 20.0,
    "LINKUSDC": 20.0,
    "LINKUSDT": 20.0,
    "AVAXUSDC": 20.0,
    "AVAXUSDT": 20.0,
}


@dataclass(frozen=True)
class VariantSpec:
    variant: str
    strategy_name: str
    deadzone: bool
    deadzone_threshold: float = DEFAULT_DEADZONE
    confirm_days: int = DEFAULT_CONFIRM_DAYS
    short_mult: float = DEFAULT_SHORT_MULT
    turnover_buf: float = DEFAULT_TURNOVER_BUF
    target_vol: float = DEFAULT_TARGET_VOL
    max_lev: float = DEFAULT_MAX_LEV
    yz_window: int = DEFAULT_YZ_WINDOW
    lookbacks: Tuple[int, ...] = DEFAULT_LOOKBACKS


VARIANT_SPECS: Dict[str, VariantSpec] = {
    "V16": VariantSpec(
        variant="V16",
        strategy_name="TSMOM_V2_V16",
        deadzone=False,
    ),
    "V17": VariantSpec(
        variant="V17",
        strategy_name="TSMOM_V2_V17",
        deadzone=True,
    ),
}


@dataclass(frozen=True)
class SmoothRiskState:
    """Method C (M3): continuous vol targeting + smooth DD scaling + 12.5% rebalance band."""

    active_mult: float
    target_mult: float
    vol_mult: float
    dd_mult: float
    current_dd: float
    rebalanced: bool
    n_trades_used: int
    rolling_r_vol: Optional[float]


def yang_zhang_vol(df: pd.DataFrame, window: int = DEFAULT_YZ_WINDOW) -> pd.Series:
    """20-day annualized Yang-Zhang volatility (exact replica of run_m1_tsmom.py)."""
    o = np.log(df["open"] / df["close"].shift(1))
    c = np.log(df["close"] / df["open"])
    u = np.log(df["high"] / df["open"])
    d = np.log(df["low"] / df["open"])
    rs = u * (u - c) + d * (d - c)
    k = 0.34 / (1.34 + (window + 1.0) / (window - 1.0))
    var_o = o.rolling(window, min_periods=window).var(ddof=1)
    var_c = c.rolling(window, min_periods=window).var(ddof=1)
    var_rs = rs.rolling(window, min_periods=window).mean()
    yz_var = (var_o + k * var_c + (1.0 - k) * var_rs).clip(lower=1e-12)
    return np.sqrt(yz_var) * math.sqrt(ANN_DAYS)


def signal_sign(df: pd.DataFrame, lookbacks: Sequence[int] = DEFAULT_LOOKBACKS) -> pd.Series:
    """Multi-horizon sign(r) ensemble (exact replica of run_m1_tsmom.py)."""
    close = df["close"]
    sigs = []
    for lb in lookbacks:
        mom = close / close.shift(lb) - 1.0
        sigs.append(np.sign(mom))
    out = pd.concat(sigs, axis=1).mean(axis=1)
    out[close.shift(max(lookbacks)).isna()] = np.nan
    return out


def apply_deadzone_confirm(
    sig: pd.Series,
    deadzone: float = DEFAULT_DEADZONE,
    confirm_days: int = DEFAULT_CONFIRM_DAYS,
) -> pd.Series:
    """Pindza (2026) dead zone + 2-day confirmation filter (exact replica of run_m1_tsmom.py)."""
    vals = sig.values
    out = np.full(len(vals), np.nan)
    active_dir = 0  # -1, 0, +1
    cand_dir = 0
    cand_streak = 0
    for t in range(len(vals)):
        v = vals[t]
        if np.isnan(v):
            active_dir = 0
            cand_dir = 0
            cand_streak = 0
            continue
        raw_dir = 1 if v >= deadzone else (-1 if v <= -deadzone else 0)
        if raw_dir == active_dir:
            cand_dir = active_dir
            cand_streak = confirm_days
        else:
            if raw_dir == cand_dir:
                cand_streak += 1
            else:
                cand_dir = raw_dir
                cand_streak = 1
            if cand_streak >= confirm_days:
                active_dir = cand_dir
        if active_dir == 0:
            out[t] = 0.0
        elif active_dir == 1:
            out[t] = max(0.0, v) if v > 0 else 0.0
        else:
            out[t] = min(0.0, v) if v < 0 else 0.0
    return pd.Series(out, index=sig.index)


def compute_variant_weights(
    panel: Mapping[str, pd.DataFrame],
    symbols: Sequence[str],
    spec: VariantSpec,
) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Compute causal daily signals, YZ vols, target weights, and turnover-buffered exec weights.

    Matches run_m1_tsmom.py::run_variant() exactly:
      - Equal weight across active valid symbols each day (raw_w / n_active)
      - Asymmetric short multiplier (0.5x) applied to negative signals before vol scaling
      - Turnover buffer (20%): always execute sign flips or exits to flat; otherwise
        rebalance only when |tgt - prev| > turnover_buf * max(|tgt|, 0.05).

    Returns:
      (target_w_df, exec_w_df, signal_df, vol_df) indexed by union of sorted date indices.
    """
    all_dates = sorted({d for sym in symbols if sym in panel for d in panel[sym].index})
    n = len(all_dates)
    m = len(symbols)
    if n == 0 or m == 0:
        empty = pd.DataFrame(index=all_dates, columns=list(symbols), dtype=float)
        return empty, empty.copy(), empty.copy(), empty.copy()

    raw_w = np.zeros((n, m), dtype=float)
    valid = np.zeros((n, m), dtype=bool)
    sig_mat = np.full((n, m), np.nan, dtype=float)
    vol_mat = np.full((n, m), np.nan, dtype=float)

    for j, sym in enumerate(symbols):
        if sym not in panel:
            continue
        df = panel[sym].reindex(all_dates)
        s_raw = signal_sign(df, lookbacks=spec.lookbacks)
        s = (
            apply_deadzone_confirm(
                s_raw, deadzone=spec.deadzone_threshold, confirm_days=spec.confirm_days
            )
            if spec.deadzone
            else s_raw
        )
        v = yang_zhang_vol(df, window=spec.yz_window)
        s_arr = s.values.astype(float)
        v_arr = v.values.astype(float)
        sig_mat[:, j] = s_arr
        vol_mat[:, j] = v_arr
        ok = (~np.isnan(s_arr)) & (~np.isnan(v_arr)) & (v_arr > 1e-6)
        valid[:, j] = ok
        sig_adj = np.where(s_arr < 0, s_arr * spec.short_mult, s_arr)
        w = np.where(
            ok,
            np.clip(
                sig_adj * (spec.target_vol / np.where(ok, v_arr, 1.0)),
                -spec.max_lev,
                spec.max_lev,
            ),
            0.0,
        )
        raw_w[:, j] = w

    n_active = valid.sum(axis=1)
    target_w = np.zeros((n, m), dtype=float)
    for t in range(n):
        if n_active[t] > 0:
            target_w[t, :] = raw_w[t, :] / float(n_active[t])

    w_exec = np.zeros((n, m), dtype=float)
    for t in range(n):
        if t == 0:
            w_exec[t, :] = target_w[t, :]
            continue
        prev = w_exec[t - 1, :]
        tgt = target_w[t, :]
        if spec.turnover_buf <= 0.0:
            w_exec[t, :] = tgt
        else:
            for j in range(m):
                if not valid[t, j]:
                    w_exec[t, j] = 0.0
                    continue
                # Always execute sign flips or exits to flat
                if (prev[j] * tgt[j] < 0) or (tgt[j] == 0.0 and prev[j] != 0.0):
                    w_exec[t, j] = tgt[j]
                else:
                    band = spec.turnover_buf * max(abs(tgt[j]), 0.05)
                    if abs(tgt[j] - prev[j]) > band:
                        w_exec[t, j] = tgt[j]
                    else:
                        w_exec[t, j] = prev[j]

    cols = list(symbols)
    return (
        pd.DataFrame(target_w, index=all_dates, columns=cols),
        pd.DataFrame(w_exec, index=all_dates, columns=cols),
        pd.DataFrame(sig_mat, index=all_dates, columns=cols),
        pd.DataFrame(vol_mat, index=all_dates, columns=cols),
    )


def compute_smooth_risk_multiplier(
    trade_r_history: Sequence[float],
    sleeve_equity: float,
    sleeve_peak_equity: float,
    prev_active_mult: float = 1.0,
    *,
    target_r_vol: float = 1.5,
    min_trades_vol: int = 15,
    vol_window: int = 30,
    vol_floor_sd: float = 0.4,
    vol_mult_min: float = 0.50,
    vol_mult_max: float = 1.25,
    dd_max: float = 0.15,
    dd_floor: float = 0.25,
    rebalance_band: float = 0.125,
) -> SmoothRiskState:
    """Method C (M3): continuous vol targeting + smooth DD scaling + 12.5% rebalance band.

    Exact replica of run_m3_kelly.py::simulate_sizing_methods() -> C_VOL_DD_SMOOTH:
      - Rolling 30-trade R-vol targeting vs 1.5R target (when >= 15 trades):
          v_mult = clip(1.5 / max(vol_hat, 0.4), 0.50, 1.25)
        else v_mult = 1.0
      - Smooth linear DD scaling per strategy sleeve:
          cur_dd = (peak - eq) / peak  (if peak > 0 else 0.0)
          dd_mult = clip(1.0 - 0.75 * (cur_dd / 0.15), 0.25, 1.0)
      - Combined target:
          m_target = clip(v_mult * dd_mult, 0.25, 1.25)
      - 12.5% rebalance band:
          if |m_target - m_active| / max(m_active, 1e-6) >= 0.125 -> m_active = m_target
    """
    n_trades = len(trade_r_history)
    vol_hat: Optional[float] = None
    if n_trades >= min_trades_vol:
        window = np.asarray(trade_r_history[-vol_window:], dtype=float)
        vol_hat = float(window.std(ddof=1))
        v_mult = float(np.clip(target_r_vol / max(vol_hat, vol_floor_sd), vol_mult_min, vol_mult_max))
    else:
        v_mult = 1.0

    peak = max(float(sleeve_peak_equity), float(sleeve_equity), 0.0)
    cur_dd = (peak - float(sleeve_equity)) / peak if peak > 0 else 0.0
    cur_dd = max(0.0, cur_dd)
    slope = 1.0 - dd_floor
    dd_mult = float(np.clip(1.0 - slope * (cur_dd / dd_max), dd_floor, 1.0))

    m_target = float(np.clip(v_mult * dd_mult, dd_floor, vol_mult_max))
    m_active = float(prev_active_mult) if prev_active_mult > 0 else 1.0
    rebalanced = False
    if abs(m_target - m_active) / max(m_active, 1e-6) >= rebalance_band:
        m_active = m_target
        rebalanced = True

    return SmoothRiskState(
        active_mult=m_active,
        target_mult=m_target,
        vol_mult=v_mult,
        dd_mult=dd_mult,
        current_dd=cur_dd,
        rebalanced=rebalanced,
        n_trades_used=min(n_trades, vol_window),
        rolling_r_vol=vol_hat,
    )

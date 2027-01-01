"""3-State Statistical Jump Model (JM_3STATE) regime filter — SHADOW / LOG ONLY.

Exact parity with /workspace/qt-tsmom-regime-backtest-20270102/run_r1_regime.py:
  - Features: BTC daily log-return EWMA(7), EWMA(21), downside vol EWMA(21),
    plus QQQ daily log-return EWMA(10), EWMA(21), downside vol EWMA(21)
    computed on actual QQQ trading days then forward-filled to calendar dates.
  - Expanding-window standardization + causal lambda selection over [5, 15, 30, 60, 100].
  - States ordered Bear=0 (exposure 0.0), Neutral=1 (exposure 0.5), Bull=2 (exposure 1.0).

SHADOW ONLY: Never blocks or alters any trade. Logs what would have happened to
SLINGSHOT_PULLBACK_REENTRY BUY signals (BLOCK in Bear, HALVE in Neutral, ALLOW in Bull).
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import math
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

ANN_DAYS = 365.0
COST_ONE_WAY = 0.0015
LAMBDA_GRID = [5.0, 15.0, 30.0, 60.0, 100.0]
STATE_NAMES = {0: "Bear", 1: "Neutral", 2: "Bull"}
STATE_EXPOSURE = {0: 0.0, 1: 0.5, 2: 1.0}
SLINGSHOT_SHADOW_ACTION = {0: "BLOCK", 1: "HALVE", 2: "ALLOW"}

DEFAULT_JM_STATE_PATH = "/app/data/jm_regime_state.json"
DEFAULT_JM_EVENTS_PATH = "/app/data/jm_regime_shadow_events.jsonl"


def _truthy(raw: Optional[str], default: bool = False) -> bool:
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def jm_regime_shadow_enabled() -> bool:
    return _truthy(os.getenv("JM_REGIME_SHADOW_ENABLED"), False)


def viterbi_jm(X: np.ndarray, mu: np.ndarray, lam: float) -> Tuple[np.ndarray, float, np.ndarray]:
    """Exact DP Viterbi for L0 Jump Model: sum ||x_t - mu_{s_t}||^2 + lam * I(s_t != s_{t-1})."""
    T, _d = X.shape
    K = mu.shape[0]
    dist = np.sum((X[:, None, :] - mu[None, :, :]) ** 2, axis=2)
    V = np.zeros((T, K))
    back = np.zeros((T, K), dtype=int)
    V[0] = dist[0]
    pen = lam * (1.0 - np.eye(K))
    for t in range(1, T):
        costs = V[t - 1, :, None] + pen
        back[t] = np.argmin(costs, axis=0)
        V[t] = dist[t] + costs[back[t], np.arange(K)]
    states = np.zeros(T, dtype=int)
    states[-1] = int(np.argmin(V[-1]))
    for t in range(T - 2, -1, -1):
        states[t] = back[t + 1, states[t + 1]]
    return states, float(np.min(V[-1])), V[-1]


def fit_jump_model(X: np.ndarray, K: int, lam: float, max_iter: int = 25) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Fit K-state Statistical Jump Model on standardized feature matrix X (T, d)."""
    T, d = X.shape
    score = (X[:, 0] + X[:, 1] + X[:, 3] + X[:, 4]) - (X[:, 2] + X[:, 5])
    qs = np.linspace(0, 1, K + 1)
    edges = np.quantile(score, qs)
    mu = np.zeros((K, d))
    for k in range(K):
        mask = (score >= edges[k]) & (score <= edges[k + 1] + 1e-12)
        if mask.sum() > 0:
            mu[k] = X[mask].mean(axis=0)
        else:
            mu[k] = X[int(T * (k + 0.5) / K)]

    prev_states = None
    for _ in range(max_iter):
        states, _obj, _v_last = viterbi_jm(X, mu, lam)
        if prev_states is not None and np.array_equal(states, prev_states):
            break
        prev_states = states
        for k in range(K):
            mask = states == k
            if mask.sum() >= 3:
                mu[k] = X[mask].mean(axis=0)

    c_scores = (mu[:, 0] + mu[:, 1] + mu[:, 3] + mu[:, 4]) - (mu[:, 2] + mu[:, 5])
    order = np.argsort(c_scores)
    mu_sorted = mu[order]
    states, _obj, v_last = viterbi_jm(X, mu_sorted, lam)
    return mu_sorted, states, v_last


def online_jm_filter(X_new: np.ndarray, mu: np.ndarray, lam: float, v_init: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """Strictly causal online Viterbi filtering on out-of-sample rows X_new."""
    T = X_new.shape[0]
    K = mu.shape[0]
    dist = np.sum((X_new[:, None, :] - mu[None, :, :]) ** 2, axis=2)
    pen = lam * (1.0 - np.eye(K))
    v = v_init.copy()
    states = np.zeros(T, dtype=int)
    for t in range(T):
        costs = v[:, None] + pen
        v = dist[t] + np.min(costs, axis=0)
        v = v - np.min(v)
        states[t] = int(np.argmin(v))
    return states, v


def select_lambda_expanding(X_train: np.ndarray, ret_train: np.ndarray, K: int = 3) -> float:
    """Strictly causal lambda selection inside expanding training window (65% fit / 35% val)."""
    T = len(X_train)
    split = max(120, int(T * 0.65))
    if T - split < 45:
        return 30.0
    X_fit = X_train[:split]
    X_val = X_train[split:]
    r_val = ret_train[split:]

    best_lam = 30.0
    best_score = -1e9
    for lam in LAMBDA_GRID:
        mu, _, v_last = fit_jump_model(X_fit, K, lam, max_iter=20)
        st_val, _ = online_jm_filter(X_val, mu, lam, v_last)
        exp = st_val / float(K - 1)
        w = np.concatenate([[exp[0]], exp[:-1]])
        dw = np.abs(np.diff(np.concatenate([[0.0], w])))
        net = w * r_val - dw * COST_ONE_WAY
        sd = float(np.std(net, ddof=1))
        sr = (float(np.mean(net)) / sd) * math.sqrt(ANN_DAYS) if sd > 1e-12 else -10.0
        sw_yr = float(np.sum(np.diff(st_val) != 0)) / (len(st_val) / ANN_DAYS)
        score = sr - 0.01 * max(0.0, sw_yr - 15.0)
        if score > best_score:
            best_score = score
            best_lam = lam
    return float(best_lam)


def build_jm_features(btc_df: pd.DataFrame, qqq_df: pd.DataFrame) -> Tuple[pd.DataFrame, pd.Series]:
    """Compute 6-feature matrix [btc_ewm7, btc_ewm21, btc_dd21, qqq_ewm10, qqq_ewm21, qqq_dd21]
    and BTC daily simple return series on aligned calendar dates (strictly causal)."""
    btc = btc_df.copy().sort_index()
    qqq = qqq_df.copy().sort_index()

    dates = btc.index
    qqq["lret"] = np.log(qqq["close"] / qqq["close"].shift(1))
    qqq["ret_ewm10"] = qqq["lret"].ewm(span=10, adjust=False).mean()
    qqq["ret_ewm21"] = qqq["lret"].ewm(span=21, adjust=False).mean()
    qqq_neg = qqq["lret"].clip(upper=0.0)
    qqq["dd_vol21"] = np.sqrt((qqq_neg ** 2).ewm(span=21, adjust=False).mean())
    qqq_cal = qqq[["ret_ewm10", "ret_ewm21", "dd_vol21"]].reindex(dates).ffill()

    btc["ret"] = btc["close"].pct_change(fill_method=None)
    btc["lret"] = np.log(btc["close"] / btc["close"].shift(1))
    btc["ret_ewm7"] = btc["lret"].ewm(span=7, adjust=False).mean()
    btc["ret_ewm21"] = btc["lret"].ewm(span=21, adjust=False).mean()
    btc_neg = btc["lret"].clip(upper=0.0)
    btc["dd_vol21"] = np.sqrt((btc_neg ** 2).ewm(span=21, adjust=False).mean())

    feats = pd.DataFrame(
        {
            "btc_ewm7": btc["ret_ewm7"],
            "btc_ewm21": btc["ret_ewm21"],
            "btc_dd21": btc["dd_vol21"],
            "qqq_ewm10": qqq_cal["ret_ewm10"],
            "qqq_ewm21": qqq_cal["ret_ewm21"],
            "qqq_dd21": qqq_cal["dd_vol21"],
        },
        index=dates,
    ).dropna()
    btc_ret = btc["ret"].reindex(feats.index).fillna(0.0)
    return feats, btc_ret


def compute_current_jm3_state(btc_df: pd.DataFrame, qqq_df: pd.DataFrame) -> Dict[str, Any]:
    """Fit expanding-window JM_3STATE strictly causally up to t-1 and filter latest closed bar t."""
    feats, btc_ret = build_jm_features(btc_df, qqq_df)
    if len(feats) < 200:
        raise ValueError(f"Insufficient aligned BTC+QQQ history for JM_3STATE: {len(feats)} rows")

    arr = feats.values
    ret_arr = btc_ret.values
    X_tr_raw = arr[:-1]
    r_tr = ret_arr[:-1]
    mu_f = np.mean(X_tr_raw, axis=0)
    sd_f = np.maximum(np.std(X_tr_raw, axis=0, ddof=1), 1e-8)
    X_tr = (X_tr_raw - mu_f) / sd_f
    X_last = (arr[-1:] - mu_f) / sd_f

    lam = select_lambda_expanding(X_tr, r_tr, K=3)
    mu_jm, _st_tr, v_last = fit_jump_model(X_tr, K=3, lam=lam, max_iter=25)
    st_last, _ = online_jm_filter(X_last, mu_jm, lam, v_last)
    state_int = int(st_last[-1])
    as_of = str(feats.index[-1])

    return {
        "status": "ok",
        "as_of_date": as_of,
        "state": state_int,
        "state_name": STATE_NAMES.get(state_int, "Unknown"),
        "exposure": STATE_EXPOSURE.get(state_int, 1.0),
        "slingshot_buy_shadow_action": SLINGSHOT_SHADOW_ACTION.get(state_int, "ALLOW"),
        "lambda": lam,
        "history_rows": len(feats),
        "latest_features": {k: round(float(feats.iloc[-1][k]), 6) for k in feats.columns},
    }


async def fetch_btc_daily_history(start_date: str = "2019-01-01") -> pd.DataFrame:
    """Fetch closed BTCUSDT daily bars from Binance public API (paginated)."""
    start_ms = int(datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    rows: List[Dict[str, Any]] = []
    cur = start_ms
    async with httpx.AsyncClient(timeout=20.0) as client:
        for _ in range(10):
            resp = await client.get(
                "https://api.binance.com/api/v3/klines",
                params={"symbol": "BTCUSDT", "interval": "1d", "startTime": cur, "limit": 1000},
            )
            if resp.status_code != 200:
                break
            data = resp.json()
            if not data:
                break
            for k in data:
                if int(k[6]) > now_ms:
                    continue
                dt_str = datetime.fromtimestamp(int(k[0]) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
                rows.append({"date": dt_str, "close": float(k[4])})
            last_open = int(data[-1][0])
            if len(data) < 1000 or last_open >= now_ms - 86_400_000:
                break
            cur = last_open + 86_400_000
    if not rows:
        return pd.DataFrame(columns=["close"])
    return pd.DataFrame(rows).drop_duplicates("date").sort_values("date").set_index("date")


async def fetch_qqq_daily_history(start_date: str = "2018-06-01") -> Tuple[pd.DataFrame, str]:
    """Fetch QQQ daily adjusted close from Yahoo Finance with Stooq fallback (matches fetch_data.py)."""
    headers = {"User-Agent": "Mozilla/5.0 (compatible; QuantumTradePro/1.0)"}
    p1 = int(datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())
    p2 = int(datetime.now(timezone.utc).timestamp()) + 86400

    async with httpx.AsyncClient(timeout=20.0, headers=headers) as client:
        try:
            resp = await client.get(
                "https://query1.finance.yahoo.com/v8/finance/chart/QQQ",
                params={"period1": p1, "period2": p2, "interval": "1d"},
            )
            if resp.status_code == 200:
                js = resp.json()["chart"]["result"][0]
                ts = js["timestamp"]
                q = js["indicators"]["quote"][0]
                adj = js["indicators"].get("adjclose", [{}])[0].get("adjclose", q["close"])
                closes = adj if adj is not None else q["close"]
                df = pd.DataFrame(
                    {
                        "date": pd.to_datetime(ts, unit="s", utc=True).strftime("%Y-%m-%d"),
                        "close": closes,
                    }
                ).dropna(subset=["close"]).drop_duplicates("date").sort_values("date").set_index("date")
                if len(df) >= 200:
                    return df, "yahoo"
        except Exception as exc:
            logger.warning("JM_3STATE Yahoo QQQ fetch failed: %s — trying Stooq fallback", exc)

        try:
            resp = await client.get("https://stooq.com/q/d/l/?s=qqq.us&i=d")
            if resp.status_code == 200 and "Date,Open" in resp.text[:100]:
                df = pd.read_csv(io.StringIO(resp.text))
                df.columns = [c.lower() for c in df.columns]
                df = df[df["date"] >= start_date].dropna(subset=["close"]).drop_duplicates("date").sort_values("date").set_index("date")
                if len(df) >= 200:
                    return df[["close"]], "stooq"
        except Exception as exc:
            logger.warning("JM_3STATE Stooq QQQ fallback also failed: %s", exc)

    return pd.DataFrame(columns=["close"]), "unavailable"


class JMRegimeService:
    """Daily JM_3STATE shadow regime service and Slingshot BUY shadow logger."""

    def __init__(
        self,
        state_path: Optional[str] = None,
        events_path: Optional[str] = None,
    ):
        self.state_path = Path(state_path or os.getenv("JM_REGIME_STATE_PATH", DEFAULT_JM_STATE_PATH))
        self.events_path = Path(events_path or os.getenv("JM_REGIME_EVENTS_PATH", DEFAULT_JM_EVENTS_PATH))
        self._state: Dict[str, Any] = self._load_state()

    def _load_state(self) -> Dict[str, Any]:
        try:
            if self.state_path.exists():
                return json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception as err:
            logger.warning("JM_3STATE state load skipped: %s", err)
        return {"status": "uninitialized", "state": None, "state_name": "Unknown", "exposure": 1.0}

    def _save_state(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._state, indent=2, sort_keys=True), encoding="utf-8")
            tmp.replace(self.state_path)
        except Exception as err:
            logger.warning("JM_3STATE state save failed: %s", err)

    async def refresh_state(self) -> Dict[str, Any]:
        """Fetch BTC + QQQ daily bars and recompute JM_3STATE causally. Fail-safe on error."""
        if not jm_regime_shadow_enabled():
            return {"status": "disabled"}
        try:
            btc_df, (qqq_df, qqq_src) = await asyncio.gather(
                fetch_btc_daily_history("2019-01-01"),
                fetch_qqq_daily_history("2018-06-01"),
            )
            if btc_df.empty or qqq_df.empty:
                logger.warning(
                    "JM_3STATE fail-safe: data unavailable (btc_rows=%d, qqq_rows=%d, qqq_src=%s) — keeping prior state",
                    len(btc_df),
                    len(qqq_df),
                    qqq_src,
                )
                self._state["last_error"] = f"data_unavailable(btc={len(btc_df)},qqq={len(qqq_df)},src={qqq_src})"
                self._state["last_attempt_utc"] = datetime.now(timezone.utc).isoformat()
                self._save_state()
                return self._state

            res = compute_current_jm3_state(btc_df, qqq_df)
            res["qqq_source"] = qqq_src
            res["updated_utc"] = datetime.now(timezone.utc).isoformat()
            res["shadow_only"] = True
            self._state = res
            self._save_state()
            logger.info(
                "[JM_3STATE] updated as_of=%s state=%s (%d) exposure=%.1f lambda=%.1f qqq_src=%s slingshot_buy_shadow=%s",
                res["as_of_date"],
                res["state_name"],
                res["state"],
                res["exposure"],
                res["lambda"],
                qqq_src,
                res["slingshot_buy_shadow_action"],
            )
            return res
        except Exception as exc:
            logger.warning("JM_3STATE fail-safe refresh error: %s — keeping prior state", exc)
            self._state["last_error"] = str(exc)
            self._state["last_attempt_utc"] = datetime.now(timezone.utc).isoformat()
            self._save_state()
            return self._state

    def log_slingshot_shadow_decision(
        self,
        *,
        symbol: str,
        direction: str,
        broker: str = "ctrader",
        entry_price: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """Log what JM_3STATE would have done to a SLINGSHOT_PULLBACK_REENTRY BUY signal.
        Strictly shadow-only: NEVER blocks or modifies the signal.
        """
        if not jm_regime_shadow_enabled():
            return None
        if str(direction or "").upper() != "BUY":
            return None

        state_int = self._state.get("state")
        state_name = self._state.get("state_name", "Unknown")
        would_action = SLINGSHOT_SHADOW_ACTION.get(state_int, "UNKNOWN") if state_int is not None else "UNKNOWN"
        event = {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "strategy": "SLINGSHOT_PULLBACK_REENTRY",
            "symbol": symbol,
            "direction": "BUY",
            "broker": broker,
            "entry_price": entry_price,
            "jm3_state": state_int,
            "jm3_state_name": state_name,
            "jm3_as_of_date": self._state.get("as_of_date"),
            "jm3_lambda": self._state.get("lambda"),
            "would_action": would_action,
            "blocked": False,
        }
        logger.info(
            "[JM_REGIME_SHADOW] SLINGSHOT_PULLBACK_REENTRY BUY %s (%s): state=%s (as_of=%s, lam=%s) -> would=%s (SHADOW ONLY — not blocking)",
            symbol,
            broker,
            state_name,
            self._state.get("as_of_date"),
            self._state.get("lambda"),
            would_action,
        )
        try:
            self.events_path.parent.mkdir(parents=True, exist_ok=True)
            with self.events_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(event) + "\n")
        except Exception as err:
            logger.debug("JM_REGIME_SHADOW event append failed: %s", err)
        return event

    def get_status(self, recent_limit: int = 20) -> Dict[str, Any]:
        events: List[Dict[str, Any]] = []
        counts = {"BLOCK": 0, "HALVE": 0, "ALLOW": 0, "UNKNOWN": 0}
        try:
            if self.events_path.exists():
                lines = self.events_path.read_text(encoding="utf-8").splitlines()
                for line in lines:
                    if not line.strip():
                        continue
                    try:
                        ev = json.loads(line)
                        act = str(ev.get("would_action", "UNKNOWN"))
                        counts[act] = counts.get(act, 0) + 1
                        events.append(ev)
                    except Exception:
                        continue
        except Exception:
            pass
        return {
            "enabled": jm_regime_shadow_enabled(),
            "shadow_only": True,
            "current": self._state,
            "slingshot_buy_shadow_counts": counts,
            "recent_shadow_events": events[-recent_limit:],
        }

    async def run_loop(self) -> None:
        logger.info("JM_3STATE shadow regime service starting (enabled=%s)", jm_regime_shadow_enabled())
        await self.refresh_state()
        while True:
            now = datetime.now(timezone.utc)
            target = now.replace(hour=0, minute=5, second=0, microsecond=0)
            if target <= now:
                target = target + timedelta(days=1)
            await asyncio.sleep(max(60.0, (target - now).total_seconds()))
            await self.refresh_state()


jm_regime_service = JMRegimeService()

"""Ordered market-data provider fallback for Yahoo-style history requests.

history(symbol, period, interval) returns a pandas DataFrame shaped like
yfinance.Ticker(symbol).history(...) (DatetimeIndex in UTC named Date /
Datetime; columns Open, High, Low, Close, Volume). Providers are tried in
order; an exception, a timeout, or an empty result counts as a failure and the
next provider is tried. A provider that failed for a symbol is skipped for that
symbol for a short cooldown.

Configuration (environment):
  MARKET_DATA_PROVIDERS           comma list overriding the order for every asset
                                  class, e.g. "ctrader,yahoo,polygon"
  MARKET_DATA_TIMEOUT_SEC         per-provider timeout (default 8)
  MARKET_DATA_COOLDOWN_SEC        cooldown after a failure (default 300)
  MARKET_DATA_CTRADER_ENABLED     allow the cTrader provider (default true)
  MARKET_DATA_FALLBACK_DISABLED   "true" restores plain yfinance behaviour

Default order:
  metals  ctrader, yahoo, polygon, twelvedata, alphavantage, goldapi
  forex   ctrader, yahoo, polygon, twelvedata
  crypto  yahoo, binance
  other   yahoo, polygon, twelvedata, alphavantage

Price basis: Yahoo GC=F/SI=F/PL=F/PA=F are COMEX/NYMEX futures. cTrader
(XAUUSD/XAGUSD/XPTUSD/XPDUSD), Polygon C:XAUUSD, Twelve Data XAU/USD, Alpha
Vantage and gold-api.com are spot prices, which usually sit slightly below the
front futures contract.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import pandas as pd

logger = logging.getLogger(__name__)

COLUMNS = ["Open", "High", "Low", "Close", "Volume"]

_METAL_SPOT = {
    "GC=F": "XAUUSD", "GOLD": "XAUUSD", "XAUUSD": "XAUUSD", "XAUUSD=X": "XAUUSD", "XAU/USD": "XAUUSD",
    "SI=F": "XAGUSD", "SILVER": "XAGUSD", "XAGUSD": "XAGUSD", "XAGUSD=X": "XAGUSD", "XAG/USD": "XAGUSD",
    "PL=F": "XPTUSD", "XPTUSD": "XPTUSD", "XPTUSD=X": "XPTUSD", "XPT/USD": "XPTUSD",
    "PA=F": "XPDUSD", "XPDUSD": "XPDUSD", "XPDUSD=X": "XPDUSD", "XPD/USD": "XPDUSD",
}
_GOLDAPI_SYMBOL = {"XAUUSD": "XAU", "XAGUSD": "XAG", "XPTUSD": "XPT", "XPDUSD": "XPD"}

_DEFAULT_ORDER = {
    "metal": ["ctrader", "yahoo", "polygon", "twelvedata", "alphavantage", "goldapi"],
    "forex": ["ctrader", "yahoo", "polygon", "twelvedata"],
    "crypto": ["yahoo", "binance"],
    "other": ["yahoo", "polygon", "twelvedata", "alphavantage"],
}

_lock = threading.Lock()
_cooldown_until: Dict[Tuple[str, str], float] = {}
_last_served: Dict[str, str] = {}
_executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="mdfallback")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


def _truthy(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def empty_frame() -> pd.DataFrame:
    df = pd.DataFrame({c: pd.Series(dtype="float64") for c in COLUMNS})
    df.index = pd.DatetimeIndex([], tz="UTC", name="Date")
    return df


def asset_class_of(symbol: str) -> str:
    s = (symbol or "").upper().strip()
    if s in _METAL_SPOT:
        return "metal"
    if s.endswith("=X"):
        return "metal" if s[:-2] in _METAL_SPOT else "forex"
    if s.endswith("-USD") or s.endswith("-USDT") or s.endswith("USDT") or s.endswith("USDC"):
        return "crypto"
    if len(s) == 6 and s.isalpha() and s[:3] in ("EUR", "GBP", "USD", "AUD", "NZD", "CAD", "CHF", "JPY"):
        return "forex"
    return "other"


def provider_order(symbol: str) -> List[str]:
    raw = os.getenv("MARKET_DATA_PROVIDERS", "").strip()
    if raw:
        order = [p.strip().lower() for p in raw.split(",") if p.strip()]
    else:
        order = list(_DEFAULT_ORDER[asset_class_of(symbol)])
    if not _truthy("MARKET_DATA_CTRADER_ENABLED", True):
        order = [p for p in order if p != "ctrader"]
    return order


def _period_days(period: str) -> float:
    p = (period or "1mo").strip().lower()
    try:
        if p.endswith("d"):
            return float(p[:-1])
        if p.endswith("wk"):
            return float(p[:-2]) * 7
        if p.endswith("mo"):
            return float(p[:-2]) * 30.5
        if p.endswith("y"):
            return float(p[:-1]) * 365
    except ValueError:
        pass
    if p == "ytd":
        return float(datetime.now(timezone.utc).timetuple().tm_yday)
    return 3650.0 if p == "max" else 31.0


_INTERVAL_MINUTES = {
    "1m": 1, "2m": 2, "5m": 5, "15m": 15, "30m": 30, "60m": 60, "90m": 90,
    "1h": 60, "4h": 240, "1d": 1440, "5d": 7200, "1wk": 10080, "1mo": 43200,
}


def _frame(rows: List[Dict[str, Any]], interval: str) -> pd.DataFrame:
    """rows: dicts with ts (epoch seconds or date string) + open/high/low/close/volume."""
    if not rows:
        return empty_frame()
    idx: List[pd.Timestamp] = []
    data: List[List[float]] = []
    for r in rows:
        ts = r["ts"]
        if isinstance(ts, (int, float)):
            stamp = pd.Timestamp(float(ts), unit="s", tz="UTC")
        else:
            stamp = pd.Timestamp(ts)
            stamp = stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")
        c = r.get("close")
        if c is None:
            continue
        try:
            c = float(c)
        except (TypeError, ValueError):
            continue
        if c <= 0 or c != c:
            continue
        o = float(r["open"]) if r.get("open") not in (None, "") else c
        h = float(r["high"]) if r.get("high") not in (None, "") else max(o, c)
        l = float(r["low"]) if r.get("low") not in (None, "") else min(o, c)
        try:
            v = float(r.get("volume") or 0)
        except (TypeError, ValueError):
            v = 0.0
        idx.append(stamp)
        data.append([o, h, l, c, v])
    if not data:
        return empty_frame()
    df = pd.DataFrame(data, columns=COLUMNS, index=pd.DatetimeIndex(idx))
    df = df[~df.index.duplicated(keep="last")].sort_index()
    df.index.name = "Date" if interval in ("1d", "5d", "1wk", "1mo") else "Datetime"
    return df


def _get_json(url: str, params: Optional[Dict[str, Any]] = None, timeout: float = 8.0) -> Any:
    """GET JSON via urllib, so httpx's INFO request logging never records URLs containing API keys."""
    import json
    import urllib.error
    import urllib.parse
    import urllib.request
    safe = url.split("?")[0]
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 QuantumTrade"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code} from {safe}") from None
    except Exception as e:
        raise RuntimeError(f"{type(e).__name__} from {safe}") from None


# ── providers ────────────────────────────────────────────────────────────────

def _yahoo(symbol: str, period: str, interval: str) -> pd.DataFrame:
    import yfinance as yf
    return yf.Ticker(symbol).history(period=period, interval=interval)


def _ctrader_symbol(symbol: str) -> Optional[str]:
    s = symbol.upper().strip()
    if s in _METAL_SPOT:
        return _METAL_SPOT[s]
    if s.endswith("=X") and len(s) == 8:
        return s[:-2]
    if s.endswith("-USD"):
        return s[:-4] + "USD"
    if len(s) == 6 and s.isalpha():
        return s
    return None


_CTRADER_PERIOD = {
    "1m": "M1", "2m": "M2", "5m": "M5", "15m": "M15", "30m": "M30",
    "60m": "H1", "1h": "H1", "4h": "H4", "1d": "D1", "1wk": "W1",
}


def _ctrader(symbol: str, period: str, interval: str) -> pd.DataFrame:
    from backend.services import ctrader_service as ct_mod
    svc = ct_mod.ctrader_service
    # A separate process (tests, scripts) holds a fresh, unconnected instance
    # whose dry-run mode would return synthetic bars. Only use a live session.
    if not svc.is_connected or getattr(svc, "_dry_run", True):  # is_connected is a property
        return empty_frame()
    ct_sym = _ctrader_symbol(symbol)
    ct_period = _CTRADER_PERIOD.get(interval)
    if not ct_sym or not ct_period:
        return empty_frame()
    minutes = _INTERVAL_MINUTES.get(interval, 1440)
    count = int(_period_days(period) * (1440.0 / minutes) * (5.0 / 7.0)) + 3
    count = max(3, min(count, 1500))
    raw = svc.get_trendbars(symbol=ct_sym, period=ct_period, count=count) or []
    rows = []
    for b in raw:
        if b.get("synthetic"):
            return empty_frame()
        t = b.get("time")
        if t is None and b.get("timestamp") is not None:
            t = float(b["timestamp"]) / 1000.0
        if t is None:
            continue
        t = float(t)
        if t > 1e12:
            t /= 1000.0
        rows.append({"ts": t, "open": b.get("open"), "high": b.get("high"),
                     "low": b.get("low"), "close": b.get("close"), "volume": b.get("volume")})
    return _frame(rows, interval)


def _binance_symbol(symbol: str) -> Optional[str]:
    s = symbol.upper().strip()
    if s.endswith("-USD"):
        return s[:-4] + "USDT"
    if s.endswith("-USDT"):
        return s[:-5] + "USDT"
    if s.endswith(("USDT", "USDC")):
        return s
    return None


def _binance(symbol: str, period: str, interval: str) -> pd.DataFrame:
    bsym = _binance_symbol(symbol)
    binterval = {"60m": "1h"}.get(interval, interval)
    if not bsym or binterval not in ("1m", "5m", "15m", "30m", "1h", "4h", "1d", "1wk"):
        return empty_frame()
    minutes = _INTERVAL_MINUTES.get(interval, 1440)
    limit = int(_period_days(period) * 1440.0 / minutes) + 2
    limit = max(2, min(limit, 1000))
    data = _get_json("https://api.binance.com/api/v3/klines",
                     {"symbol": bsym, "interval": binterval, "limit": limit})
    rows = [{"ts": k[0] / 1000.0, "open": k[1], "high": k[2], "low": k[3], "close": k[4], "volume": k[5]}
            for k in data or []]
    return _frame(rows, interval)


def _polygon_ticker(symbol: str) -> Optional[str]:
    s = symbol.upper().strip()
    cls = asset_class_of(s)
    if cls == "metal":
        return "C:" + _METAL_SPOT[s]
    if cls == "forex":
        return "C:" + s.replace("=X", "")
    if cls == "crypto":
        b = _binance_symbol(s)
        return "X:" + b[:-4] + "USD" if b else None
    if s.startswith("^"):
        return "I:" + {"^GSPC": "SPX", "^NDX": "NDX", "^VIX": "VIX", "^DJI": "DJI"}.get(s, s[1:])
    if s.replace("-", "").replace(".", "").isalpha():
        return s
    return None


_POLYGON_SPAN = {
    "1m": (1, "minute"), "5m": (5, "minute"), "15m": (15, "minute"), "30m": (30, "minute"),
    "60m": (1, "hour"), "1h": (1, "hour"), "4h": (4, "hour"), "1d": (1, "day"), "1wk": (1, "week"),
}


def _polygon(symbol: str, period: str, interval: str) -> pd.DataFrame:
    key = os.getenv("POLYGON_API_KEY", "")
    tk = _polygon_ticker(symbol)
    span = _POLYGON_SPAN.get(interval)
    if not key or not tk or not span:
        return empty_frame()
    end = datetime.now(timezone.utc).date()
    start = end - timedelta(days=int(_period_days(period)) + 1)
    url = f"https://api.polygon.io/v2/aggs/ticker/{tk}/range/{span[0]}/{span[1]}/{start}/{end}"
    j = _get_json(url, {"apiKey": key, "adjusted": "true", "sort": "asc", "limit": 50000})
    rows = [{"ts": x["t"] / 1000.0, "open": x.get("o"), "high": x.get("h"), "low": x.get("l"),
             "close": x.get("c"), "volume": x.get("v")} for x in (j.get("results") or [])]
    return _frame(rows, interval)


def _twelvedata_symbol(symbol: str) -> Optional[str]:
    s = symbol.upper().strip()
    cls = asset_class_of(s)
    if cls == "metal":
        spot = _METAL_SPOT[s]
        return f"{spot[:3]}/{spot[3:]}"
    if cls == "forex":
        p = s.replace("=X", "")
        return f"{p[:3]}/{p[3:]}"
    if cls == "crypto":
        b = _binance_symbol(s)
        return f"{b[:-4]}/USD" if b else None
    if s.startswith("^"):
        return {"^GSPC": "SPX", "^NDX": "NDX", "^DJI": "DJI"}.get(s)
    return s if s.isalpha() else None


_TD_INTERVAL = {"1m": "1min", "5m": "5min", "15m": "15min", "30m": "30min", "60m": "1h",
                "1h": "1h", "4h": "4h", "1d": "1day", "1wk": "1week"}


def _twelvedata(symbol: str, period: str, interval: str) -> pd.DataFrame:
    key = os.getenv("TWELVEDATA_API_KEY", "")
    td_sym = _twelvedata_symbol(symbol)
    td_int = _TD_INTERVAL.get(interval)
    if not key or not td_sym or not td_int:
        return empty_frame()
    minutes = _INTERVAL_MINUTES.get(interval, 1440)
    size = int(_period_days(period) * 1440.0 / minutes * (1.0 if minutes >= 1440 else 5.0 / 7.0)) + 3
    size = max(3, min(size, 5000))
    j = _get_json("https://api.twelvedata.com/time_series",
                  {"symbol": td_sym, "interval": td_int, "outputsize": size,
                   "timezone": "UTC", "apikey": key})
    if j.get("status") != "ok":
        raise RuntimeError(f"twelvedata: {str(j.get('message', ''))[:120]}")
    rows = [{"ts": v["datetime"], "open": v.get("open"), "high": v.get("high"), "low": v.get("low"),
             "close": v.get("close"), "volume": v.get("volume")} for v in j.get("values") or []]
    return _frame(rows, interval)


def _alphavantage(symbol: str, period: str, interval: str) -> pd.DataFrame:
    key = os.getenv("ALPHAVANTAGE_API_KEY", "")
    s = symbol.upper().strip()
    if not key or interval != "1d":
        return empty_frame()
    if asset_class_of(s) == "metal" and _METAL_SPOT[s] in ("XAUUSD", "XAGUSD"):
        metal = "GOLD" if _METAL_SPOT[s] == "XAUUSD" else "SILVER"
        j = _get_json("https://www.alphavantage.co/query",
                      {"function": "GOLD_SILVER_HISTORY", "symbol": metal,
                       "interval": "daily", "apikey": key})
        if not j.get("data"):
            raise RuntimeError(f"alphavantage: {str(j)[:120]}")
        cutoff = pd.Timestamp(datetime.now(timezone.utc) - timedelta(days=_period_days(period) + 3))
        rows = [{"ts": d["date"], "close": d.get("price")} for d in j["data"]
                if pd.Timestamp(d["date"], tz="UTC") >= cutoff]
        return _frame(rows, interval)
    return empty_frame()


def _goldapi(symbol: str, period: str, interval: str) -> pd.DataFrame:
    """Keyless spot quote. Only a current price, so it yields a single row."""
    s = symbol.upper().strip()
    if asset_class_of(s) != "metal":
        return empty_frame()
    g = _GOLDAPI_SYMBOL[_METAL_SPOT[s]]
    j = _get_json(f"https://api.gold-api.com/price/{g}")
    price = j.get("price")
    if not price:
        return empty_frame()
    ts = j.get("updatedAt") or datetime.now(timezone.utc).isoformat()
    return _frame([{"ts": ts, "close": price}], interval)


_PROVIDERS: Dict[str, Callable[[str, str, str], pd.DataFrame]] = {
    "yahoo": _yahoo,
    "ctrader": _ctrader,
    "binance": _binance,
    "polygon": _polygon,
    "twelvedata": _twelvedata,
    "alphavantage": _alphavantage,
    "goldapi": _goldapi,
}


# ── chain ────────────────────────────────────────────────────────────────────

def _usable(df: Optional[pd.DataFrame]) -> bool:
    if df is None or len(df) == 0 or "Close" not in df.columns:
        return False
    try:
        return bool(df["Close"].notna().any())
    except Exception:
        return False


def history_with_source(symbol: str, period: str = "1mo", interval: str = "1d",
                        providers: Optional[List[str]] = None) -> Tuple[pd.DataFrame, Optional[str]]:
    if _truthy("MARKET_DATA_FALLBACK_DISABLED", False):
        return _yahoo(symbol, period, interval), "yahoo"
    sym = (symbol or "").upper().strip()
    order = providers or provider_order(sym)
    timeout = _env_float("MARKET_DATA_TIMEOUT_SEC", 8.0)
    cooldown = _env_float("MARKET_DATA_COOLDOWN_SEC", 300.0)
    failures: List[str] = []
    skipped: List[str] = []
    for name in order:
        fn = _PROVIDERS.get(name)
        if fn is None:
            continue
        key = (name, sym)
        with _lock:
            cooling = _cooldown_until.get(key, 0.0) > time.time()
        if cooling:
            skipped.append(name)
            continue
        try:
            fut = _executor.submit(fn, symbol, period, interval)
            df = fut.result(timeout=timeout)
            if _usable(df):
                with _lock:
                    _cooldown_until.pop(key, None)
                    prev = _last_served.get(sym)
                    _last_served[sym] = name
                if prev != name and (prev is not None or name != order[0] or failures or skipped):
                    detail = []
                    if failures:
                        detail.append("failed: " + ", ".join(failures))
                    if skipped:
                        detail.append("cooling: " + ", ".join(skipped))
                    logger.info("MarketData: %s %s/%s served by %s%s", sym, period, interval, name,
                                (" (" + "; ".join(detail) + ")") if detail else "")
                df = df.copy()
                df.attrs["provider"] = name
                return df, name
            reason = "empty"
        except FutureTimeout:
            reason = f"timeout>{timeout:.0f}s"
        except Exception as e:  # provider error -> next provider
            reason = f"{type(e).__name__}: {str(e)[:100]}"
        failures.append(f"{name}({reason})")
        with _lock:
            _cooldown_until[key] = time.time() + cooldown
    logger.warning("MarketData: all providers failed for %s %s/%s: %s%s", sym, period, interval,
                   ", ".join(failures) or "-", f"; cooling: {', '.join(skipped)}" if skipped else "")
    return empty_frame(), None


def history(symbol: str, period: str = "1mo", interval: str = "1d", **_ignored: Any) -> pd.DataFrame:
    """Drop-in replacement for yf.Ticker(symbol).history(period=..., interval=...)."""
    df, _ = history_with_source(symbol, period=period, interval=interval)
    return df


def reset_state() -> None:
    with _lock:
        _cooldown_until.clear()
        _last_served.clear()

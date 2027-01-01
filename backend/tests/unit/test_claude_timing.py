"""Unit tests for the shadow-only Claude timing strategy."""
import ast
import inspect
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from backend.services import claude_timing_service as cts
from backend.services.claude_timing_service import (
    SETUPS_BY_TAG, BarHistoryStore, ClaudeTimingService, adaptive_state,
    entry_exit_utc, events_for_utc_day, settlement_day, stop_price,
)

UTC = timezone.utc
YEN_BUY = SETUPS_BY_TAG["yen_buy"]
YEN_SHORT = SETUPS_BY_TAG["yen_short"]
EURO = SETUPS_BY_TAG["euro_short"]


def _bars(start, n, price=150.0):
    out = []
    t0 = int(start.timestamp())
    for k in range(n):
        p = price + 0.001 * k
        out.append({"time": t0 + 300 * k, "open": p, "high": p + 0.01, "low": p - 0.01, "close": p + 0.002})
    return out


# ------------------------------------------------------------ settlement calendar

def test_settlement_dates_on_weekdays():
    for d in (date(2026, 12, 10), date(2026, 12, 15), date(2026, 12, 25)):
        assert settlement_day(d)
    assert not settlement_day(date(2026, 12, 11))
    assert not settlement_day(date(2026, 12, 31))  # month end is not a settlement date


def test_weekend_rolls_back_to_friday():
    assert date(2026, 9, 5).weekday() == 5  # Saturday -> Friday 2026-09-04
    assert settlement_day(date(2026, 9, 4))
    assert date(2026, 4, 5).weekday() == 6  # Sunday -> Friday 2026-04-03
    assert settlement_day(date(2026, 4, 3))
    assert date(2026, 5, 10).weekday() == 6  # Sunday -> Friday 2026-05-08
    assert settlement_day(date(2026, 5, 8))
    assert not settlement_day(date(2026, 9, 3))  # Thursday is not rolled


def test_sunday_5th_rolls_to_friday():
    assert date(2025, 10, 5).weekday() == 6
    assert settlement_day(date(2025, 10, 3))


def test_yen_only_on_settlement_days_euro_every_weekday():
    thu = date(2026, 12, 3)
    assert not cts.setup_due_on(YEN_BUY, thu)
    assert cts.setup_due_on(EURO, thu)
    # 2026-12-05 is a Saturday, so Friday 2026-12-04 is a rolled settlement day
    assert date(2026, 12, 5).weekday() == 5
    assert cts.setup_due_on(YEN_BUY, date(2026, 12, 4))
    assert cts.setup_due_on(EURO, date(2026, 12, 4))
    assert not cts.setup_due_on(EURO, date(2026, 12, 5))
    assert cts.setup_due_on(YEN_SHORT, date(2026, 12, 10))


# ------------------------------------------------------------ time zones / DST

def test_tokyo_times_no_dst():
    for day in (date(2026, 1, 15), date(2026, 7, 15)):
        e, x = entry_exit_utc(YEN_BUY, day)
        assert (e.hour, e.minute) == (0, 30)
        assert (x.hour, x.minute) == (0, 55)
        e2, x2 = entry_exit_utc(YEN_SHORT, day)
        assert (e2.hour, e2.minute) == (0, 55)
        assert (x2.hour, x2.minute) == (1, 30)


def test_london_times_follow_dst():
    e_w, x_w = entry_exit_utc(EURO, date(2026, 1, 15))
    assert (e_w.hour, e_w.minute) == (9, 0)
    assert (x_w.hour, x_w.minute) == (13, 0)
    e_s, x_s = entry_exit_utc(EURO, date(2026, 7, 15))
    assert (e_s.hour, e_s.minute) == (8, 0)
    assert (x_s.hour, x_s.minute) == (12, 0)
    assert entry_exit_utc(EURO, date(2026, 3, 27))[0].hour == 9
    assert entry_exit_utc(EURO, date(2026, 3, 30))[0].hour == 8
    assert entry_exit_utc(EURO, date(2026, 10, 23))[0].hour == 8
    assert entry_exit_utc(EURO, date(2026, 10, 26))[0].hour == 9


# ------------------------------------------------------------ sequencing

def test_usdjpy_entry_exit_reverse_sequence():
    evs = events_for_utc_day(date(2026, 12, 10))
    seq = [(ev["at"].strftime("%H:%M"), ev["kind"], ev["setup"].tag) for ev in evs]
    assert seq == [
        ("00:30", "entry", "yen_buy"),
        ("00:55", "exit", "yen_buy"),
        ("00:55", "entry", "yen_short"),
        ("01:30", "exit", "yen_short"),
        ("09:00", "entry", "euro_short"),
        ("13:00", "exit", "euro_short"),
    ]


def test_summer_sequence_london_shift():
    seq = [(ev["at"].strftime("%H:%M"), ev["kind"], ev["setup"].tag)
           for ev in events_for_utc_day(date(2026, 7, 15))]
    assert ("08:00", "entry", "euro_short") in seq
    assert ("12:00", "exit", "euro_short") in seq
    assert ("00:30", "entry", "yen_buy") in seq


def test_non_settlement_day_has_only_euro():
    tags = {ev["setup"].tag for ev in events_for_utc_day(date(2026, 12, 9))}
    assert tags == {"euro_short"}


def test_weekend_has_no_events():
    assert events_for_utc_day(date(2026, 12, 12)) == []


# ------------------------------------------------------------ stops

def test_stop_computation():
    assert stop_price(YEN_BUY, 150.0) == pytest.approx(150.0 * 0.995)
    assert stop_price(YEN_SHORT, 150.0) == pytest.approx(150.0 * 1.005)
    assert stop_price(EURO, 1.1000) == pytest.approx(1.1000 * 1.01)
    assert YEN_BUY.stop_pct == 0.5 and YEN_SHORT.stop_pct == 0.5 and EURO.stop_pct == 1.0


# ------------------------------------------------------------ adaptive pause

def test_adaptive_pause_rules():
    assert adaptive_state([1.0] * 139, YEN_BUY, True)["state"] == "active"
    assert adaptive_state([1.0] * 139, YEN_BUY, False)["state"] == "unknown"
    assert adaptive_state([-1.0] * 140, YEN_BUY, True)["state"] == "paused"
    assert adaptive_state([0.0] * 140, YEN_SHORT, True)["state"] == "paused"
    assert adaptive_state([-100.0] * 50 + [1.0] * 140, YEN_BUY, True)["state"] == "active"
    assert adaptive_state([100.0] * 50 + [-0.5] * 140, YEN_BUY, True)["state"] == "paused"
    assert EURO.switch_count == 500
    assert adaptive_state([-0.1] * 500, EURO, True)["state"] == "paused"
    assert adaptive_state([0.1] * 499, EURO, True)["state"] == "active"


def test_pause_unknown_without_history(tmp_path):
    svc = ClaudeTimingService(store=BarHistoryStore(str(tmp_path)), bar_fetcher=lambda p: [])
    assert svc.pause_status(YEN_BUY, date(2026, 12, 10))["state"] == "unknown"


def test_pause_unknown_with_short_history(tmp_path):
    store = BarHistoryStore(str(tmp_path))
    store.merge("USDJPY", _bars(datetime(2026, 12, 1, tzinfo=UTC), 2000))
    svc = ClaudeTimingService(store=store, bar_fetcher=lambda p: [])
    assert svc.pause_status(YEN_BUY, date(2026, 12, 10))["state"] == "unknown"


def test_synthetic_bars_are_dropped(tmp_path):
    store = BarHistoryStore(str(tmp_path))
    bars = _bars(datetime(2026, 12, 1, tzinfo=UTC), 10)
    for b in bars:
        b["synthetic"] = True
    assert store.merge("USDJPY", bars) == []


def _history_before(entry, days=4):
    return _bars(entry - timedelta(days=days), days * 288)


def test_entry_recorded_even_when_pause_unknown(tmp_path, monkeypatch):
    recorded = []
    cts.set_shadow_recorder(lambda **kw: recorded.append(kw) or 1)
    monkeypatch.setattr(cts, "guard_metadata", lambda s: {})
    monkeypatch.setattr(cts, "sizing_metadata", lambda *a: {})
    try:
        svc = ClaudeTimingService(store=BarHistoryStore(str(tmp_path)), bar_fetcher=lambda p: [])
        day = date(2026, 12, 10)
        e, _ = entry_exit_utc(YEN_BUY, day)
        res = svc.on_entry(YEN_BUY, day, now_bars=_history_before(e))
        assert "skipped" not in res
        assert len(recorded) == 1
        import json
        reason = json.loads(recorded[0]["reason"])
        assert reason["pause_state"] == "unknown"
        assert reason["pause_source"] == "none"
    finally:
        cts.set_shadow_recorder(None)


def test_entry_recorded_when_paused_with_seed_label(tmp_path, monkeypatch):
    import json
    recorded = []
    cts.set_shadow_recorder(lambda **kw: recorded.append(kw) or 1)
    monkeypatch.setattr(cts, "guard_metadata", lambda s: {})
    monkeypatch.setattr(cts, "sizing_metadata", lambda *a: {})
    try:
        store = BarHistoryStore(str(tmp_path))
        (tmp_path / "USDJPY_M5.seed.json").write_text("{}")
        svc = ClaudeTimingService(store=store, bar_fetcher=lambda p: [])
        monkeypatch.setattr(svc, "pause_status", lambda s, d: {"state": "paused", "pause_source": "histdata_seed"})
        day = date(2026, 12, 10)
        e, _ = entry_exit_utc(YEN_BUY, day)
        res = svc.on_entry(YEN_BUY, day, now_bars=_history_before(e))
        assert res.get("recorded") == 1
        reason = json.loads(recorded[0]["reason"])
        assert reason["pause_state"] == "paused"
        assert reason["pause_source"] == "histdata_seed"
    finally:
        cts.set_shadow_recorder(None)


def test_pause_source_labels(tmp_path):
    store = BarHistoryStore(str(tmp_path))
    assert store.pause_source("EURUSD") == "none"
    store.merge("EURUSD", _bars(datetime(2026, 12, 1, tzinfo=UTC), 10))
    assert store.pause_source("EURUSD") == "ctrader_live"
    (tmp_path / "EURUSD_M5.seed.json").write_text("{}")
    assert store.pause_source("EURUSD") == "histdata_seed"


def test_missing_bar_in_hour_before_skips(tmp_path, monkeypatch):
    recorded = []
    cts.set_shadow_recorder(lambda **kw: recorded.append(kw) or 1)
    try:
        svc = ClaudeTimingService(store=BarHistoryStore(str(tmp_path)), bar_fetcher=lambda p: [])
        monkeypatch.setattr(svc, "pause_status", lambda s, d: {"state": "active"})
        day = date(2026, 12, 10)
        e, _ = entry_exit_utc(YEN_BUY, day)
        bars = [b for b in _history_before(e) if b["time"] != int(e.timestamp()) - 600]
        res = svc.on_entry(YEN_BUY, day, now_bars=bars)
        assert res.get("skipped") == "missing_bar_in_hour_before"
        assert recorded == []
    finally:
        cts.set_shadow_recorder(None)


def test_entry_records_shadow_and_exit_writes_ledger(tmp_path, monkeypatch):
    recorded = []
    cts.set_shadow_recorder(lambda **kw: recorded.append(kw) or 7)
    monkeypatch.setattr(cts, "guard_metadata", lambda s: {})
    monkeypatch.setattr(cts, "sizing_metadata", lambda *a: {"lots": 0.01, "risk_usd": 4.0})
    try:
        svc = ClaudeTimingService(store=BarHistoryStore(str(tmp_path)), bar_fetcher=lambda p: [])
        monkeypatch.setattr(svc, "pause_status", lambda s, d: {"state": "active"})
        day = date(2026, 12, 10)
        e, x = entry_exit_utc(YEN_BUY, day)
        hist = _history_before(e)
        res = svc.on_entry(YEN_BUY, day, now_bars=hist)
        assert res["recorded"] == 7
        kw = recorded[0]
        assert kw["strategy"] == "CLAUDE_TIMING_YEN_BUY" and kw["direction"] == "BUY"
        assert kw["stop_loss"] == pytest.approx(stop_price(YEN_BUY, hist[-1]["close"]))
        assert kw["take_profit"] > kw["entry_price"] * 1.05
        assert kw["source"] == "claude_timing_shadow"
        during = _bars(e, 5, price=hist[-1]["close"])
        after = _bars(x, 1, price=hist[-1]["close"] + 0.05)
        out = svc.on_exit(YEN_BUY, day, now_bars=hist + during + after)
        assert out["exit_reason"] == "time"
        assert out["exit"] == pytest.approx(after[0]["open"])
        assert (tmp_path / "claude_timing_ledger.jsonl").exists()
    finally:
        cts.set_shadow_recorder(None)


def test_stop_hit_detected_on_exit(tmp_path, monkeypatch):
    cts.set_shadow_recorder(lambda **kw: 3)
    monkeypatch.setattr(cts, "guard_metadata", lambda s: {})
    monkeypatch.setattr(cts, "sizing_metadata", lambda *a: {})
    try:
        svc = ClaudeTimingService(store=BarHistoryStore(str(tmp_path)), bar_fetcher=lambda p: [])
        monkeypatch.setattr(svc, "pause_status", lambda s, d: {"state": "active"})
        day = date(2026, 12, 10)
        e, x = entry_exit_utc(YEN_SHORT, day)
        hist = _history_before(e)
        res = svc.on_entry(YEN_SHORT, day, now_bars=hist)
        stop = res["stop"]
        during = _bars(e, 7, price=hist[-1]["close"])
        during[3]["high"] = stop + 0.01
        out = svc.on_exit(YEN_SHORT, day, now_bars=hist + during)
        assert out["exit_reason"] == "stop"
        assert out["exit"] == pytest.approx(stop)
    finally:
        cts.set_shadow_recorder(None)


# ------------------------------------------------------------ no order placement

def test_no_order_placement_possible():
    src = Path(inspect.getsourcefile(cts)).read_text(encoding="utf-8")
    tree = ast.parse(src)
    banned = {"place_order", "place_market_order", "new_order", "create_order", "close_position",
              "send_order", "execute_order", "amend_position", "cancel_order", "close_trade"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr not in banned, node.attr
        if isinstance(node, ast.Name):
            assert node.id not in banned, node.id
        if isinstance(node, ast.ImportFrom):
            for a in node.names:
                assert a.name not in banned
    assert "place_order" not in src


def test_flag_defaults_off(monkeypatch):
    monkeypatch.delenv("CLAUDE_TIMING_ENABLED", raising=False)
    assert cts.claude_timing_enabled() is False

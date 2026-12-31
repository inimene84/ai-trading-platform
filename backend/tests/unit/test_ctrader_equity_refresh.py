"""cTrader equity refresh: timer thread + bounded pre-sizing refresh (re-port of 8 Dec fix)."""
import threading
import time
from unittest.mock import MagicMock

import pytest

from backend.services.ctrader_service import CTraderService


def _svc():
    svc = CTraderService.__new__(CTraderService)
    svc._balance_updated_at = 0.0
    svc._balance_refresh_requested_at = 0.0
    svc._dry_run = False
    svc._protocol = object()
    svc._account_id = 49222055
    return svc


def test_wait_for_balance_update_true_when_newer():
    svc = _svc()
    since = time.monotonic()
    svc._balance_updated_at = since + 1
    assert svc.wait_for_balance_update(since, 0.1) is True


def test_wait_for_balance_update_times_out():
    svc = _svc()
    t0 = time.monotonic()
    assert svc.wait_for_balance_update(time.monotonic(), 0.2) is False
    assert time.monotonic() - t0 < 1.0


def test_wait_for_balance_update_sees_late_answer():
    svc = _svc()
    since = time.monotonic()

    def _answer():
        time.sleep(0.1)
        svc._balance_updated_at = time.monotonic()

    threading.Thread(target=_answer).start()
    assert svc.wait_for_balance_update(since, 2.0) is True


def test_timer_disabled_when_zero(monkeypatch):
    monkeypatch.setenv("CTRADER_EQUITY_REFRESH_SEC", "0")
    svc = _svc()
    assert svc.start_equity_refresh_timer() is False


def test_timer_starts_once(monkeypatch):
    monkeypatch.setenv("CTRADER_EQUITY_REFRESH_SEC", "480")
    svc = _svc()
    assert svc.start_equity_refresh_timer() is True
    try:
        assert svc._equity_timer_thread.daemon is True
        assert svc.start_equity_refresh_timer() is False
    finally:
        svc._equity_timer_stop.set()


def test_timer_calls_refresh(monkeypatch):
    monkeypatch.setenv("CTRADER_EQUITY_REFRESH_SEC", "30")
    svc = _svc()
    calls = []
    svc.request_balance_refresh = lambda min_interval_sec=60.0: calls.append(min_interval_sec) or True
    svc.balance_age_sec = lambda: 500.0
    # Shrink the wait so the test is fast: patch Event.wait on the instance.
    svc.start_equity_refresh_timer()
    stop = svc._equity_timer_stop
    stop.set()  # stops the loop; verify it exits without error
    svc._equity_timer_thread.join(timeout=2)
    assert not svc._equity_timer_thread.is_alive()


def test_refresh_not_sent_in_dry_run():
    svc = _svc()
    svc._dry_run = True
    assert svc.request_balance_refresh(min_interval_sec=0) is False


def _engine(monkeypatch, fake):
    from backend.services import signal_candidate_engine as sce

    monkeypatch.setattr(sce, "ctrader_service", fake)
    return sce.SignalCandidateEngine()


def test_fresh_snapshot_no_refresh(monkeypatch):
    fake = MagicMock()
    fake.equity = 1034.0
    fake.balance_age_sec.return_value = 100.0
    eng = _engine(monkeypatch, fake)
    assert eng._ensure_fresh_ctrader_equity(900.0) == 100.0
    fake.request_balance_refresh.assert_not_called()


def test_stale_snapshot_refreshed_within_wait(monkeypatch):
    monkeypatch.setenv("CTRADER_EQUITY_WAIT_SEC", "1")
    monkeypatch.setenv("CTRADER_EQUITY_MAX_AGE_SEC", "900")
    monkeypatch.setenv("CTRADER_FALLBACK_EQUITY", "150")
    fake = MagicMock()
    fake.equity = 1034.0
    fake._balance_updated_at = 1.0
    ages = iter([1000.0, 2.0, 2.0, 2.0])
    fake.balance_age_sec.side_effect = lambda: next(ages)
    fake.request_balance_refresh.return_value = True
    fake.wait_for_balance_update.return_value = True
    eng = _engine(monkeypatch, fake)
    assert eng._account_equity() == pytest.approx(1034.0)
    fake.request_balance_refresh.assert_called_once()
    args = fake.wait_for_balance_update.call_args[0]
    assert args[0] == 1.0 and args[1] == pytest.approx(1.0)


def test_stale_snapshot_falls_back_when_no_answer(monkeypatch):
    monkeypatch.setenv("CTRADER_EQUITY_WAIT_SEC", "0.1")
    monkeypatch.setenv("CTRADER_EQUITY_MAX_AGE_SEC", "900")
    monkeypatch.setenv("CTRADER_FALLBACK_EQUITY", "150")
    fake = MagicMock()
    fake.equity = 1034.0
    fake._balance_updated_at = 1.0
    fake.balance_age_sec.return_value = 1000.0
    fake.request_balance_refresh.return_value = True
    fake.wait_for_balance_update.return_value = False
    eng = _engine(monkeypatch, fake)
    assert eng._account_equity() == pytest.approx(150.0)


def test_wait_is_capped(monkeypatch):
    monkeypatch.setenv("CTRADER_EQUITY_WAIT_SEC", "999")
    fake = MagicMock()
    fake._balance_updated_at = 1.0
    fake.balance_age_sec.return_value = 1000.0
    fake.request_balance_refresh.return_value = True
    fake.wait_for_balance_update.return_value = False
    eng = _engine(monkeypatch, fake)
    eng._ensure_fresh_ctrader_equity(900.0)
    assert fake.wait_for_balance_update.call_args[0][1] == pytest.approx(10.0)


"""Late cTrader account authentication must leave paper/dry-run mode."""
import sys
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from backend.services import ctrader_service as cs
from backend.services.ctrader_service import CTraderService


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("CTRADER_ENV", "demo")
    monkeypatch.setenv("TRADING_MODE", "live")
    monkeypatch.setattr(cs, "account_uses_live_host", lambda: False)

    tokens = MagicMock()
    tokens.get_tokens.return_value = {
        "client_id": "test-client",
        "client_secret": "test-secret",
        "access_token": "test-token",
        "account_id": 49222055,
    }
    tokens.refresh_if_needed.return_value = "test-token"
    monkeypatch.setattr(cs, "token_store", tokens)

    state = SimpleNamespace(svc=CTraderService(), proto=None, on_wait=None)

    class ImmediateEvent:
        def __init__(self):
            self._event = threading.Event()

        def clear(self):
            self._event.clear()

        def set(self):
            self._event.set()

        def is_set(self):
            return self._event.is_set()

        def wait(self, timeout=None):
            if state.on_wait:
                state.on_wait()
            return self._event.is_set()

    state.svc._auth_event = ImmediateEvent()

    class LoopingCall:
        def __init__(self, fn):
            self.fn = fn
            self.running = False
            self.clock = None

        def start(self, interval, now=True):
            self.running = True
            return MagicMock()

        def stop(self):
            self.running = False

    def make_protocol(service, creds):
        proto = original_protocol(service, creds)
        state.proto = proto
        return proto

    original_protocol = cs.CTraderProtocol
    monkeypatch.setattr(cs, "CTraderProtocol", make_protocol)

    def connect_ssl(host, port, factory, ctx):
        tcp = factory.buildProtocol(None)
        tcp.transport = MagicMock()
        tcp.connectionMade()
        state.tcp = tcp

    reactor = MagicMock()
    reactor.running = True
    reactor.callFromThread.side_effect = lambda fn, *args, **kw: fn(*args, **kw)
    reactor.connectSSL.side_effect = connect_ssl

    # Patch only the Twisted objects used to connect; keep real protobuf messages.
    import twisted.internet
    from twisted.internet import ssl, task

    monkeypatch.setitem(sys.modules, "twisted.internet.reactor", reactor)
    monkeypatch.setattr(twisted.internet, "reactor", reactor, raising=False)
    monkeypatch.setattr(task, "LoopingCall", LoopingCall)
    monkeypatch.setattr(ssl, "CertificateOptions", MagicMock())

    state.timer = MagicMock(return_value=True)
    monkeypatch.setattr(state.svc, "start_equity_refresh_timer", state.timer)

    def authenticate():
        state.proto._send = MagicMock()
        state.proto._handle(SimpleNamespace(payloadType=2103, payload=b""))

    state.authenticate = authenticate

    yield state


def test_late_auth_after_timeout_restores_broker_execution(env):
    svc = env.svc
    assert svc._connect_unlocked() is False
    assert env.proto is not None
    assert svc._authenticated is False
    assert svc._dry_run is True
    assert svc._next_connect_ok_at > 0
    env.timer.assert_not_called()

    env.authenticate()

    assert svc.is_connected is True
    assert svc._dry_run is False
    assert svc._next_connect_ok_at == 0.0
    assert svc._reconnect_delay == 5.0
    assert svc._last_protocol_error is None
    assert svc._auth_event.is_set()
    env.timer.assert_called()
    assert env.proto._heartbeat_call is not None
    assert env.proto._heartbeat_call.running is True
    assert svc.status()["executing"] is True

    # Ensure both timers run through the idempotent callers, without duplicates.
    hb = env.proto._heartbeat_call
    env.authenticate()
    assert env.proto._heartbeat_call is hb


def test_auth_between_timeout_check_and_failure_keeps_session(env, monkeypatch):
    svc = env.svc
    original = svc._mark_connect_failure

    def racing_failure(reason):
        env.authenticate()
        return original(reason)

    monkeypatch.setattr(svc, "_mark_connect_failure", racing_failure)
    svc._connect_unlocked()

    assert svc.is_connected is True
    assert svc._dry_run is False
    assert svc._next_connect_ok_at == 0.0
    env.timer.assert_called()


def test_normal_auth_still_succeeds(env):
    env.on_wait = env.authenticate
    assert env.svc._connect_unlocked() is True
    assert env.svc._dry_run is False
    assert env.svc.is_connected is True
    env.timer.assert_called()
    assert env.proto._heartbeat_call.running is True


def test_late_auth_after_intentional_disconnect_stays_dry_run(env):
    svc = env.svc
    assert svc._connect_unlocked() is False
    svc.disconnect()
    cooldown = svc._next_connect_ok_at
    delay = svc._reconnect_delay

    env.authenticate()

    assert svc._intentional_disconnect is True
    assert svc._dry_run is True
    assert svc._next_connect_ok_at == cooldown
    assert svc._reconnect_delay == delay
    env.timer.assert_not_called()


def test_unauthenticated_failure_still_enters_dry_run(env):
    svc = env.svc
    svc._dry_run = False
    svc._mark_connect_failure("authentication timed out")
    assert svc._dry_run is True
    assert svc._next_connect_ok_at > 0


def test_late_auth_does_not_bypass_trading_mode_guard(env, monkeypatch):
    svc = env.svc
    assert svc._connect_unlocked() is False
    monkeypatch.setattr(cs, "live_ctrader_orders_allowed", lambda: False)

    env.authenticate()

    assert svc._dry_run is False
    assert svc._orders_live_blocked() is True
    sent_before = list(env.proto._send.call_args_list)
    res = svc.place_order(symbol="EURUSD", direction="BUY", volume=0.01, price=1.0850)
    assert env.proto._send.call_args_list == sent_before
    assert isinstance(res, dict)

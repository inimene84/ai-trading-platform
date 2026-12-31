"""Binance paper book: phantom legs (no DB trade) are reconciled and not counted."""
from unittest.mock import patch

from backend.services.trading_loop import TradingLoopService
from backend.services.unified_trading import PaperTradingEngine
from backend.services.portfolio_risk_manager import crypto_cluster_state


def _legs():
    return [
        {"symbol": "ETHUSDC", "side": "BUY", "quantity": 0.5, "entry_price": 2000.0},
        {"symbol": "LINKUSDC", "side": "BUY", "quantity": 10.0, "entry_price": 15.0},
        {"symbol": "BTCUSDT", "side": "BUY", "quantity": 0.01, "entry_price": 90000.0},
    ]


def _loop():
    return TradingLoopService.__new__(TradingLoopService)


def test_legs_with_db_trade_filters_phantoms():
    loop = _loop()
    with patch.object(TradingLoopService, "_open_db_trade_symbols", return_value={"BTCUSDC"}):
        kept = loop._paper_legs_with_db_trade(_legs())
    assert [p["symbol"] for p in kept] == ["BTCUSDT"]


def test_cluster_count_uses_real_positions_only():
    loop = _loop()
    with patch.object(TradingLoopService, "_open_db_trade_symbols", return_value=set()):
        kept = loop._paper_legs_with_db_trade(_legs())
    state = crypto_cluster_state(kept, new_symbol="SOLUSDC", new_notional=100.0, equity=10000.0)
    assert state["count"] == 1 and state["count_ok"]


def test_unreadable_db_keeps_all_legs():
    loop = _loop()
    with patch.object(TradingLoopService, "_open_db_trade_symbols", return_value=None):
        assert len(loop._paper_legs_with_db_trade(_legs())) == 3


def test_reconcile_waits_for_grace_then_drops(monkeypatch):
    monkeypatch.setenv("PAPER_PHANTOM_LEG_GRACE_SEC", "600")
    loop = _loop()
    dropped = []

    class _UT:
        def drop_paper_position_leg(self, sym, side, sid=None):
            dropped.append((sym, side))
            return 1.0

    with patch.object(TradingLoopService, "_is_live_binance", return_value=False), \
         patch.object(TradingLoopService, "_open_db_trade_symbols", return_value={"BTCUSDT"}), \
         patch.object(TradingLoopService, "_crypto_session_id", return_value="binance_paper"), \
         patch("backend.services.trading_loop.UnifiedTrading", _UT), \
         patch("backend.services.trading_loop.time.time", return_value=1000.0):
        kept = loop._reconcile_paper_phantom_legs(_legs())
        assert len(kept) == 3 and not dropped  # within grace: still blocks entries
    with patch.object(TradingLoopService, "_is_live_binance", return_value=False), \
         patch.object(TradingLoopService, "_open_db_trade_symbols", return_value={"BTCUSDT"}), \
         patch.object(TradingLoopService, "_crypto_session_id", return_value="binance_paper"), \
         patch("backend.services.trading_loop.UnifiedTrading", _UT), \
         patch("backend.services.trading_loop.time.time", return_value=1700.0):
        kept = loop._reconcile_paper_phantom_legs(_legs())
    assert [p["symbol"] for p in kept] == ["BTCUSDT"]
    assert sorted(dropped) == [("ETHUSDC", "BUY"), ("LINKUSDC", "BUY")]


def test_reconcile_never_runs_on_live_book():
    loop = _loop()
    with patch.object(TradingLoopService, "_is_live_binance", return_value=True), \
         patch.object(TradingLoopService, "_open_db_trade_symbols") as dbq:
        assert len(loop._reconcile_paper_phantom_legs(_legs())) == 3
    dbq.assert_not_called()


def test_engine_drop_position_leg():
    eng = PaperTradingEngine()
    pid = eng.create_portfolio("t-phantom", 1000.0, leverage=10.0)
    pf = eng._portfolios[pid]
    pf["positions"]["ETHUSDC"] = {"long": 0.5, "short": 0, "long_cost_basis": 2000.0,
                                  "short_cost_basis": 0.0, "short_margin_used": 0.0}
    eng._recompute_margin_used(pf)
    assert pf["margin_used"] > 0
    assert eng.drop_position_leg(pid, "ETHUSDC", "BUY") == 0.5
    assert eng.get_positions(pid) == []
    assert pf["margin_used"] == 0.0
    assert eng.drop_position_leg(pid, "ETHUSDC", "BUY") == 0.0


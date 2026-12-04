import asyncio
from fastapi import APIRouter
from pydantic import BaseModel
from typing import List

from backend.backtesting.crypto_backtester import CryptoBacktestEngine

router = APIRouter()

class BacktestRequest(BaseModel):
    symbols: List[str]
    interval: str = "15m"
    limit: int = 1500
    initial_capital: float = 1000.0


def _run_crypto_backtest_isolated(req: BacktestRequest):
    """Execute backtest in a dedicated thread/event-loop so live API & /health never stall."""
    engine = CryptoBacktestEngine(
        symbols=req.symbols,
        interval=req.interval,
        initial_capital=req.initial_capital,
        limit=req.limit,
    )
    return asyncio.run(engine.run())


@router.post("/crypto")
async def run_crypto_backtest(req: BacktestRequest):
    """
    Run the Crypto Backtester directly, bypassing live LLM/Kronos calls
    to rapidly test technical strategies on Binance klines without blocking Uvicorn.
    """
    results = await asyncio.to_thread(_run_crypto_backtest_isolated, req)
    return {"status": "success", "results": results}

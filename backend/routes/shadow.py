"""Shadow strategy analytics API routes."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Query

from backend.services.shadow_strategy_tracker import (
    get_shadow_summary,
    list_shadow_trades,
    resolve_open_shadow_trades,
)

router = APIRouter(prefix="/shadow", tags=["shadow"])


@router.get("/summary")
async def shadow_summary(
    strategy: Optional[str] = Query(None, description="Filter by strategy name"),
    symbol: Optional[str] = Query(None, description="Filter by symbol"),
    broker: Optional[str] = Query(None, description="Filter by broker (ctrader / binance_futures)"),
):
    """Per-strategy, per-symbol, and per-direction shadow outcomes over 7, 14, and 30 days."""
    return get_shadow_summary(
        windows=(7, 14, 30),
        strategy=strategy,
        symbol=symbol,
        broker=broker,
    )


@router.get("/trades")
async def shadow_trades(
    limit: int = Query(100, ge=1, le=1000),
    strategy: Optional[str] = Query(None),
    symbol: Optional[str] = Query(None),
    status: Optional[str] = Query(None, description="open | tp | sl | timeout | unresolved"),
    broker: Optional[str] = Query(None),
):
    """List recent shadow strategy trades."""
    rows = list_shadow_trades(
        limit=limit,
        strategy=strategy,
        symbol=symbol,
        status=status,
        broker=broker,
    )
    return {"count": len(rows), "trades": rows}


@router.post("/resolve")
async def shadow_resolve_now(limit: int = Query(1000, ge=1, le=5000)):
    """Trigger an immediate resolution pass for open shadow trades using live bars."""
    stats = await resolve_open_shadow_trades(limit=limit)
    return {"status": "ok", "stats": stats}


@router.get("/limit-pullback/summary")
async def shadow_limit_pullback_summary(
    days: float = Query(7.0, ge=0.1, le=90.0, description="Lookback window in days"),
):
    """Shadow-only limit-pullback entry results vs market entry and always-short."""
    from backend.services.shadow_limit_pullback import summarize

    return summarize(days=days)

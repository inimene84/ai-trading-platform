"""API routes for TSMOM v2 (V16/V17) Binance paper sleeves and JM_3STATE shadow regime filter."""

from __future__ import annotations

from fastapi import APIRouter, Query

from backend.services.jm_regime_service import jm_regime_service
from backend.services.tsmom_v2_service import tsmom_v2_service

router = APIRouter()


@router.get("/tsmom-v2/status")
def get_tsmom_v2_status():
    """Side-by-side status, open positions, smooth-risk state, and performance for V16 and V17."""
    return tsmom_v2_service.get_status()


@router.post("/tsmom-v2/rebalance")
async def trigger_tsmom_v2_rebalance(force: bool = Query(default=False)):
    """Trigger an idempotent paper rebalance pass for TSMOM_V2_V16 and TSMOM_V2_V17."""
    return await tsmom_v2_service.evaluate_once(force=force)


@router.get("/regime/jm3")
def get_jm3_regime_status(recent_limit: int = Query(default=20, ge=1, le=200)):
    """Current JM_3STATE shadow regime state and Slingshot BUY shadow log summary."""
    return jm_regime_service.get_status(recent_limit=recent_limit)


@router.post("/regime/jm3/refresh")
async def refresh_jm3_regime():
    """Recompute JM_3STATE regime causally from BTC + QQQ daily bars."""
    return await jm_regime_service.refresh_state()

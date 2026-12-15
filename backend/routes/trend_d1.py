"""Read-only status endpoints for the TREND_D1_ENSEMBLE paper sleeve (no mutations, no orders)."""

from __future__ import annotations

from fastapi import APIRouter, Query

from backend.database.connection import SessionLocal
from backend.database.models import TrendD1Daily, TrendD1Fill
from backend.services.trend_d1 import VARIANTS, TrendD1Config, summarize

router = APIRouter(prefix="/trend-d1", tags=["trend-d1"])


def _cfg() -> TrendD1Config:
    try:
        return TrendD1Config.from_env()
    except ValueError:
        return TrendD1Config()


@router.get("/status")
def trend_d1_status() -> dict:
    """90-day review summary: paper vs backtest tracking, drawdown vs kill line, trades, fees, funding, vs benchmark."""
    cfg = _cfg()
    with SessionLocal() as s:
        out = summarize(s, cfg)
    out["enabled"] = cfg.enabled
    return out


@router.get("/daily")
def trend_d1_daily(variant: str = Query("A"), limit: int = Query(120, ge=1, le=2000)) -> dict:
    variant = variant.upper()
    if variant not in VARIANTS:
        return {"error": f"unknown variant; choose one of {sorted(VARIANTS)}"}
    with SessionLocal() as s:
        rows = (
            s.query(TrendD1Daily).filter(TrendD1Daily.variant == variant)
            .order_by(TrendD1Daily.date.desc(), TrendD1Daily.symbol).limit(limit).all()
        )
        return {
            "variant": variant,
            "rows": [
                {"date": r.date, "symbol": r.symbol, "close": r.close, "equity": r.equity, "weight": r.target_weight,
                 "replay_weight": r.replay_weight, "paper_ret": r.paper_ret, "replay_ret": r.replay_ret, "delta_bp": r.delta_bp,
                 "fees": r.fees, "funding_paid": r.funding_paid, "replay_funding_assumed": r.replay_funding_assumed}
                for r in rows
            ],
        }


@router.get("/fills")
def trend_d1_fills(variant: str = Query("A"), limit: int = Query(100, ge=1, le=1000)) -> dict:
    variant = variant.upper()
    if variant not in VARIANTS:
        return {"error": f"unknown variant; choose one of {sorted(VARIANTS)}"}
    with SessionLocal() as s:
        rows = s.query(TrendD1Fill).filter(TrendD1Fill.variant == variant).order_by(TrendD1Fill.ts.desc()).limit(limit).all()
        return {
            "variant": variant,
            "rows": [
                {"ts": r.ts.isoformat() if r.ts else None, "symbol": r.symbol, "action": r.action, "bootstrap": r.bootstrap, "qty": r.qty,
                 "ref_price": r.ref_price, "fill_price": r.fill_price, "fee": r.fee, "weight_before": r.weight_before,
                 "weight_after": r.weight_after, "equity": r.equity, "trip_id": r.trip_id, "trip_pnl": r.trip_pnl}
                for r in rows
            ],
        }

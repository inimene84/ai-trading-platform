"""Read-only report for the log-only devil's-advocate experiment (no mutations, no orders)."""

from __future__ import annotations

from fastapi import APIRouter, Query

from backend.services.devils_advocate import devils_advocate_report

router = APIRouter(prefix="/devils-advocate", tags=["devils-advocate"])


@router.get("/report")
def devils_advocate_report_endpoint(days: int = Query(30, ge=1, le=365)) -> dict:
    """Win rate / avg R / PF by verdict (closed trades) and score correlation."""
    return devils_advocate_report(days=days)

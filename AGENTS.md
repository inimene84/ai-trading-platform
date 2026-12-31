# AGENTS.md — QuantumTrade Pro

Guidance for AI coding agents working in this repository. Read this before making changes.

## Project Overview

**QuantumTrade Pro** is a multi-broker quantitative execution platform for Binance Futures and cTrader.  
It runs in **demo / paper mode** while strategy edge is validated. Live deployment requires explicit double-lock confirmation.

The system is fail-closed by design. Do not weaken risk gates, order routing, or live authorization without an explicit request.

## Repository Layout

```
backend/          FastAPI application (Python 3.11+)
  main.py         App entrypoint and background task supervision
  routes/         REST API routers
  services/       Trading loop, decision engine, risk guard, broker services
  agents/         Active analysts + _archive/ for retired persona agents
  strategies/     Technical strategies
  brokers/        Broker abstraction
  database/       SQLAlchemy models
  tests/          pytest suite
frontend/         React + Vite dashboard
docs/             Architecture, ops, and ML notes
workflows/        n8n workflow exports
```

## Safety Rules

- Never disable or bypass fail-closed risk gates.
- Paper and live books must remain partitioned.
- Do not commit secrets, `.env` files, or API keys.
- Prefer small, tested changes over large refactors.
- All live-related changes require explicit confirmation.

## Current Focus

- Demo/paper validation of Donchian H1, Slingshot, and related strategies.
- Risk parameter tuning and geometry validation.
- Clean, maintainable codebase after history reset.

## Testing

```bash
cd backend
pytest
ruff check .
```

## Deployment

See [DEPLOYMENT.md](DEPLOYMENT.md).  
Primary runtime is Docker Compose on the trading VPS.

# QuantumTrade Pro

<div align="center">

![QuantumTrade Pro](docs/assets/screenshots/dashboard.png)

[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11-blue.svg)](https://www.python.org/downloads/)
[![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)](docker-compose.yml)
[![FastAPI](https://img.shields.io/badge/FastAPI-005571?logo=fastapi)](https://fastapi.tiangolo.com)
[![Security](https://img.shields.io/badge/Security-Fail--Closed-emerald)](backend/security.py)

**Institutional-grade multi-broker quantitative execution platform.**  
Autonomous, fail-closed risk management for Binance Futures and cTrader.

[Dashboard](#live-dashboard) • [Architecture](#system-architecture) • [Risk & Safety](#fail-closed-safety-stack) • [Deployment](#quickstart)

</div>

---

## Overview

QuantumTrade Pro is a production-oriented algorithmic trading system built for continuous operation across **crypto perpetuals** (Binance Futures) and **institutional FX/metals** (cTrader).

It is not a conversational agent experiment. It is a quantitative execution engine with:

- **Fail-closed risk core** — double-lock live authorization, rolling drawdown gates, book partitioning, and geometry validation.
- **Conformal ML gating** — LightGBM meta-labeling with purged cross-validation and uncertainty intervals.
- **Multi-venue execution** — asynchronous event loop, per-symbol locks, and GTX maker routing.
- **Stratified memory** — FINMEM-style vector memory in Qdrant for regime and reflection layers.

Currently running in **demo / paper mode** while strategy edge is validated. Live deployment requires explicit double-lock confirmation.

---

## System Architecture

```mermaid
flowchart LR
    classDef left fill:#0f172a,stroke:#22d3ee,stroke-width:2px,color:#f8fafc;
    classDef core fill:#1e1b4b,stroke:#e879ff,stroke-width:3px,color:#f8fafc;
    classDef right fill:#0f172a,stroke:#a855f7,stroke-width:2px,color:#f8fafc;
    classDef store fill:#022c22,stroke:#059669,stroke-width:1px,color:#f8fafc;

    subgraph Signals["Signals & Ingestion"]
        NEWS["News & Macro Feeds"]:::left
        FINMEM["FINMEM Memory"]:::left
        REGIME["Regime Classifier"]:::left
        ML["Meta-Labeling Gate"]:::left
    end

    subgraph Risk["Fail-Closed Risk Core"]
        GATE{"Live Double-Lock"}:::core
        DRAWDOWN["Rolling Drawdown"]:::core
        GEOMETRY["SL/TP Geometry"]:::core
        DECISION["Decision Engine"]:::core
    end

    subgraph Execution["Execution"]
        ROUTER["Unified Router"]:::right
        BINANCE["Binance Futures"]:::right
        CTRADER["cTrader"]:::right
    end

    Signals --> Risk --> Execution
    Execution -.-> store[(State & Metrics)]
```

---

## Live Dashboard

Real captures from the deployment (user details and balances blurred).

| Trading Desk | Markets |
|---|---|
| ![Dashboard](docs/assets/screenshots/dashboard.png) | ![Markets](docs/assets/screenshots/markets.png) |

---

## Fail-Closed Safety Stack

| Layer | Behavior |
|---|---|
| **Live Deploy Double-Lock** | Refuses startup without `CONFIRM_LIVE_DEPLOY` + auth |
| **Rolling Drawdown** | Halts new entries on peak-to-trough limit |
| **Book Partitioning** | Paper and live books never mix |
| **Geometry Gate** | Rejects setups where broker min-stop destroys R:R |
| **Sentry** | Auto-resume disabled on live cash by default |

---

## Quickstart

```bash
git clone https://github.com/inimene84/ai-trading-platform.git
cd ai-trading-platform
cp .env.example .env
# Set ADMIN_API_KEY and broker credentials
docker compose up -d
curl http://localhost:8001/health
```

See [DEPLOYMENT.md](DEPLOYMENT.md) for production notes.

---

## Repository Status

- Clean history (single snapshot commit).
- Unused investor-persona agents archived under `backend/agents/_archive/`.
- Active strategies and risk layer preserved.
- Full operational backup exists on the trading VPS.

---

## Disclaimer

This software is for research and quantitative development. Trading leveraged products involves substantial risk of loss. No financial advice is provided.

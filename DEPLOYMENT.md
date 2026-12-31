# DEPLOYMENT.md — QuantumTrade Pro

## Current Environment

The platform runs on a Hostinger VPS under Docker Compose.  
Primary mode is **demo / paper**. Live deployment is double-locked and requires explicit confirmation.

## Stack

| Component | Role |
|-----------|------|
| FastAPI backend | Core trading loop, risk, execution |
| Frontend | React dashboard |
| Postgres | Application state |
| InfluxDB | Metrics and telemetry |
| Qdrant | Vector memory |
| n8n | Research and shadow workflows |
| Nginx | Reverse proxy |

## Quick Start (local / VPS)

```bash
git clone https://github.com/inimene84/ai-trading-platform.git
cd ai-trading-platform
cp .env.example .env
# Configure ADMIN_API_KEY and broker credentials
docker compose up -d
curl http://localhost:8001/health
```

## Safety Notes

- `CONFIRM_LIVE_DEPLOY` must be explicitly set for live mode.
- Sentry auto-resume is disabled for live cash by default.
- Paper and live books are partitioned.
- Geometry and min-edge gates reject invalid setups.

## Backup

Full operational backup exists on the trading VPS.  
GitHub holds the clean current snapshot only.

## Further Reading

- [README.md](README.md) — overview and architecture
- [AGENTS.md](AGENTS.md) — guidance for coding agents
- `docs/OPS_RUNBOOK.md` — operational procedures

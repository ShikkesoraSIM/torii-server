# torii-server

Backend API server for [Torii](https://toriinova.com), an independent community rhythm game platform. Built on FastAPI, MySQL, and Redis.

Originally forked from [g0v0-server](https://github.com/GooGuTeam/g0v0-server) (GooGuTeam) under AGPL-3.0, and adapted for Torii with custom difficulty/performance calculation services, matchmaking, cosmetics, adaptive mirror routing, and server-authoritative validation.

## Stack

- **API:** Python 3.13 / FastAPI (`uv`)
- **Database:** MySQL 8.0 + Alembic migrations
- **Cache & Pub/Sub:** Redis
- **Performance Services:** .NET 10 / .NET 8 calculators for real-time score and PP calculation
- **Spectator & Multiplayer:** Interop with `torii-server-spectator` over an internal network

## Quick Start (Local Dev)

### 1. Requirements

- Docker & Docker Compose

### 2. Setup

```bash
cp .env.example .env
```

Ensure shared secrets (`JWT_SECRET_KEY`, `SHARED_INTEROP_SECRET`) match your local spectator service configuration.

### 3. Run

```bash
docker compose up -d
```

On first run, Alembic applies database migrations automatically on startup.

- API health check: `http://localhost:9000/health`
- Status observatory: `http://localhost:9000/status`

### Useful Commands

```bash
# View app logs
docker compose logs -f app

# Run migrations manually
docker compose exec app uv run --no-sync g0v0-migrate upgrade-all

# Stop containers
docker compose down
```

## License & Attribution

This repository is licensed under the **GNU Affero General Public License v3.0 (AGPL-3.0)** (see `LICENSE`). All upstream copyright notices and third-party attributions are preserved in full.

> Torii is an independent community project and is not affiliated with, endorsed by, or sponsored by ppy Pty Ltd or any third-party rhythm game.

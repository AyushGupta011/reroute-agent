# Local Setup Guide

> **Mock / Test Mode Notice:** By default, all flights (`fake` or `mock_airline`), buses (`fake`), and payments are **simulated**. No real bookings or real charges are made.

## Prerequisites
- **Python 3.13** and **`uv`**
- **Node.js 20+** and **`npm`** (verified with Node 22)
- **Docker Desktop** (for PostgreSQL 16 and Redis 7)

## 1. Configure Environment
```powershell
Copy-Item .env.example .env
```
Key defaults in `.env.example`:
- `POSTGRES_PORT=5433` (avoids conflicting with an existing local Postgres on `5432`)
- `DATABASE_URL=postgresql+psycopg://travel:travel@localhost:5433/travel_recovery`
- `REDIS_URL=redis://localhost:6379/0`
- `FLIGHT_PROVIDER=fake` (`mock_airline` is also supported; `duffel_test` is skipped in this build)
- `MOCK_AIRLINE_ADMIN_ENABLED=false` (keep disabled outside automated tests; port `8090` is internal only in Compose)
- `PROVIDER_TIMEOUT_SECONDS=130`, `LEASE_TTL_SECONDS=180`, `STALE_BOOKING_THRESHOLD_SECONDS=180` — the app fails fast on startup if `LEASE_TTL_SECONDS <= PROVIDER_TIMEOUT_SECONDS` or `STALE_BOOKING_THRESHOLD_SECONDS <= PROVIDER_TIMEOUT_SECONDS`.
- Optional keys (system works without them): `GROQ_API_KEY`, `TELEGRAM_BOT_TOKEN`, `AEROAPI_API_KEY`.

In `APP_ENV=production`, startup also fails fast if `WEBHOOK_HMAC_SECRET` / `SESSION_SECRET` are missing, shorter than 16 characters, or left as placeholder values, if `CORS_ORIGINS` contains `*`, or if `MOCK_AIRLINE_ADMIN_ENABLED=true`.

## 2. Option A — Full Docker Compose (one command)
```powershell
$env:POSTGRES_PORT="5433"
docker compose up --build
```
Services:
- Demo UI: `http://localhost:3000`
- FastAPI: `http://localhost:8000` (`GET /health`)
- Internal-only `mock_airline`: `http://mock_airline:8090` (not published on host)
- Postgres: `127.0.0.1:5433`, Redis: `127.0.0.1:6379`

*(If Docker Desktop fails pulling `python:3.13-slim` with `x509: certificate signed by unknown authority`, trust your proxy/antivirus root CA in Docker Desktop — never disable TLS verification — or use Option B below.)*

## 3. Option B — Local Python + Node Against Docker Postgres & Redis
```powershell
# Start only Postgres (5433) and Redis (6379)
$env:POSTGRES_PORT="5433"
docker compose up -d --wait postgres redis

# Install Python deps & migrate
uv sync --python 3.13
$env:DATABASE_URL="postgresql+psycopg://travel:travel@127.0.0.1:5433/travel_recovery"
uv run alembic upgrade head
```
Run in separate terminals:
1. API: `uv run uvicorn app.api.main:app --host 127.0.0.1 --port 8000`
2. Worker (outbox relay + queue consumer + recovery sweeps + optional Telegram long polling): `uv run python -m app.workers.consumer`
3. Demo UI:
   ```powershell
   cd web
   npm install
   npm run dev
   ```
   Open `http://localhost:3000`. Next.js proxies `/api/*` to `http://127.0.0.1:8000/*` so `HttpOnly` session cookies work same-origin.

*(Optional)* To test `FLIGHT_PROVIDER=mock_airline` locally:
```powershell
uv run uvicorn mock_airline.app:app --host 127.0.0.1 --port 8090
```
and set `FLIGHT_PROVIDER=mock_airline` and `MOCK_AIRLINE_BASE_URL=http://127.0.0.1:8090` in `.env`.

## 4. Running Tests
```powershell
# Unit + mocked HTTP contract tests
uv run pytest tests/unit -v -rs

# Real local mock_airline HTTP integration tests
uv run pytest tests/integration/test_mock_airline_http.py -v -rs

# Real Postgres + Redis integration tests (disposable DB on port 5433)
docker compose exec -T postgres psql -U travel -d postgres -c "DROP DATABASE IF EXISTS travel_recovery_test;" -c "CREATE DATABASE travel_recovery_test;"
$env:TEST_DATABASE_URL="postgresql+psycopg://travel:travel@127.0.0.1:5433/travel_recovery_test"
$env:DATABASE_URL=$env:TEST_DATABASE_URL
$env:TEST_REDIS_URL="redis://127.0.0.1:6379/1"
uv run alembic upgrade head
uv run pytest tests/integration/test_postgres_redis.py -v -rs

# Linter & web type-check/build
uv run ruff check .
cd web && npm run lint && npm run build
```

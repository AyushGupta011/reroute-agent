# Travel Disruption Recovery Agent

A Clean Architecture Python/FastAPI service, Redis background worker, and Next.js demo UI for recovering from cancelled flights — built with explicit approval gates, strict idempotency, crash/timeout recovery, simulated payment accounting, and an append-only audit timeline.

> **Mock / Simulated Data Only:** This build uses synthetic providers (`fake` and `mock_airline` for flights; `fake` for buses) and a Postgres-backed simulated payment ledger. No real bookings or real payments are made.

---

## Features

- **Explicit approval gate:** Options are ranked and presented with an expiry window (`APPROVAL_TTL_SECONDS`). Nothing is held or booked without user approval via the isolated demo web session or linked Telegram user.
- **Deterministic ranking & IST display:** Timestamps are stored in UTC and displayed in IST (`UTC+05:30`). Eligible options are filtered by budget, latest door-to-door arrival (including destination transfer time + user buffer), allowed modes, origin/destination, and seat availability, then sorted by:
  1. Door-to-door arrival time
  2. Converted price
  3. Transfer count
  4. `option_id` (deterministic tie-breaker)
- **Strict idempotency & concurrency control:**
  - Unique disruption deduplication by `event_id` and `(trip_id, flight_number, flight_date)`.
  - Partial unique index ensuring at most one active booking per disruption.
  - Lease-based worker claims with background lease renewal during slow provider calls and compare-and-swap (CAS) version checks.
  - Transactional outbox relaying jobs from Postgres to Redis (`travel:jobs`).
- **Mandatory pre-booking re-check:** Price and availability are re-checked immediately before holding payment. If an option sells out or rises in price, the user is re-prompted with updated options.
- **Safe timeout & `UNKNOWN` reconciliation:**
  - Ambiguous provider errors or timeouts never trigger a blind retry of `POST /v1/orders` and never prematurely release payment.
  - Durable `payment_hold_ref`, `payment_capture_ref`, and `payment_release_ref` are persisted before calling the payment ledger.
  - Periodic worker sweeps handle approval expiry, stale `APPROVED` / `PAYMENT_HELD` / `BOOKING` recovery, `UNKNOWN` status lookups (up to `MAX_UNKNOWN_STATUS_CHECKS`, then flagged for manual review), and pending payment settlements.
- **Explicit retries:** New attempts after `FAILED` or `EXPIRED` are only allowed when no attempt is active/`UNKNOWN`/`CONFIRMED` and prior payments are settled (`NONE` or `RELEASED`).
- **No silent provider fallback:** Flight, flight-status, and bus providers are resolved strictly from config. `duffel_test` is intentionally disabled in this build.
- **Optional integrations (system works fully without them):**
  - **Groq + LangGraph** (`GROQ_API_KEY`) for natural-language preference parsing and short option explanations, with deterministic regex/template fallback.
  - **Telegram Bot API** (`TELEGRAM_BOT_TOKEN`) for long-polling approval callbacks using opaque single-use server-side tokens (`<= 64` bytes) and token-redacting log filters.
  - **FlightAware AeroAPI v4** (`AEROAPI_API_KEY`) polling adapter (cleanly disabled without a key).
- **Security & isolation:** HMAC-SHA256 webhook verification (`x-webhook-signature`), per-session HTTP-only cookie isolation (`tdra_demo_session`) for demo trips, Redis-backed rate limiting (with in-memory fallback), scrubbed public API/timeline fields, and fail-fast startup validation.

---

## Architecture

### System Overview

```mermaid
flowchart LR
    Web["Next.js Demo UI (:3000)"] -- "/api/* rewrite" --> API["FastAPI (:8000)"]
    Webhook["Flight Status Webhook"] -- "HMAC-SHA256" --> API
    API --> PG["PostgreSQL 16 (State, Audit, Outbox, Payments)"]
    API --> Redis["Redis 7 (Queue & Rate Limit)"]
    Worker["Background Worker"] -- "outbox relay & sweeps" --> PG
    Worker -- "dequeue jobs" --> Redis
    Worker --> Providers["fake | mock_airline (:8090)"]
    Worker --> TG["Telegram Bot API (optional)"]
    Worker --> Groq["Groq + LangGraph (optional)"]
    Worker --> Aero["AeroAPI v4 (optional)"]
```

### Booking State Machine

```mermaid
stateDiagram-v2
    [*] --> DETECTED
    DETECTED --> SEARCHED
    DETECTED --> NO_OPTIONS
    SEARCHED --> APPROVED
    SEARCHED --> EXPIRED
    APPROVED --> PAYMENT_HELD
    APPROVED --> SEARCHED : re-check changed/unavailable
    APPROVED --> NO_OPTIONS
    APPROVED --> EXPIRED
    APPROVED --> FAILED
    PAYMENT_HELD --> BOOKING
    PAYMENT_HELD --> FAILED
    BOOKING --> CONFIRMED
    BOOKING --> FAILED
    BOOKING --> UNKNOWN
    UNKNOWN --> CONFIRMED
    UNKNOWN --> FAILED
    NO_OPTIONS --> [*]
    EXPIRED --> [*]
    CONFIRMED --> [*]
    FAILED --> [*]
```

---

## Project Structure

```text
.
├── app/
│   ├── settings.py          # Env settings (.env) with fail-fast validation
│   ├── domain/              # Pure models, Money/FX, ranking, state machine, fallback parser, UTC/IST utils
│   ├── ports/               # Protocol/interface definitions for providers, repo, payments, notifier, etc.
│   ├── usecases/            # handle_cancellation, search_options, book_option, reconcile_booking, retry_booking
│   ├── adapters/            # Postgres repo/outbox/payments, Redis queue, mock_airline, fake data, Groq, Telegram, AeroAPI
│   ├── api/                 # FastAPI app, schemas, security (HMAC/sessions), rate limiting, DI container
│   └── workers/             # consumer.py: outbox relay, job consumer, Telegram polling, recovery sweeps
├── mock_airline/            # Standalone mock airline HTTP service (:8090) with fault injection
├── web/                     # Next.js 15 + React 19 + Tailwind CSS demo UI (:3000)
├── alembic/                 # Database migrations (reads DATABASE_URL from env)
├── tests/                   # Pytest test suite
├── Dockerfile
├── docker-compose.yml
├── pyproject.toml
├── uv.lock
├── .python-version          # 3.13
└── .env.example
```

---

## Quick Start (Docker Compose)

1. **Create `.env` from the example:**

   ```bash
   cp .env.example .env
   ```

   *(On Windows PowerShell: `Copy-Item .env.example .env`)*

2. **Build and start all services:**

   ```bash
   docker compose up --build
   ```

   Compose starts `postgres` (host port `5433`), `redis` (`6379`), `mock_airline` (internal only on `8090`), runs `migrate` (`alembic upgrade head`), then starts `api` (`8000`), `worker`, and `web` (`3000`).

3. **Open the app:**
   - **Demo Web UI:** http://localhost:3000
   - **API Swagger Docs:** http://localhost:8000/docs
   - **Health Check:** http://localhost:8000/health

4. **Walk through the demo flow:**
   1. Create a synthetic `DEL → BOM` demo trip (configure max budget, arrival buffer, and whether buses are allowed).
   2. Click **Cancel my flight** — a cancellation event is written alongside an outbox job, picked up by the worker, and ranked options appear in IST.
   3. Click **Approve (Mock)** on an option to run re-check, simulated payment hold, mock booking, and confirmation.
   4. Inspect the **Audit Timeline** on the right for every state transition and event detail.

---

## Local Development (Without Full Compose)

**Prerequisites:** Python `3.13` (pinned in `.python-version`), [uv](https://docs.astral.sh/uv/), Node.js `20+`, and Docker (for Postgres and Redis).

1. **Install Python dependencies:**

   ```bash
   uv sync --locked
   ```

2. **Copy `.env.example` to `.env`** and start Postgres and Redis:

   ```bash
   docker compose up -d postgres redis
   ```

3. **Run database migrations:**

   > `alembic.ini` defaults to port `5432`, while Compose maps Postgres to host port `5433`. Make sure `DATABASE_URL` is exported in your shell before migrating.

   - **PowerShell:**
     ```powershell
     $env:DATABASE_URL="postgresql+psycopg://travel:travel@localhost:5433/travel_recovery"
     uv run alembic upgrade head
     ```
   - **Bash / zsh:**
     ```bash
     export DATABASE_URL="postgresql+psycopg://travel:travel@localhost:5433/travel_recovery"
     uv run alembic upgrade head
     ```

4. **Start backend services (separate terminals):**

   - API:
     ```bash
     uv run uvicorn app.api.main:app --reload --port 8000
     ```
   - Worker:
     ```bash
     uv run python -m app.workers.consumer
     ```
   - Optional standalone Mock Airline service (set `FLIGHT_PROVIDER=mock_airline` and `MOCK_AIRLINE_BASE_URL=http://localhost:8090` in `.env`):
     ```bash
     uv run uvicorn mock_airline.app:app --port 8090
     ```

5. **Start the Next.js demo UI:**

   ```bash
   cd web
   npm install
   npm run dev
   ```

   By default, `web/next.config.ts` proxies `/api/*` to `BACKEND_INTERNAL_URL` (`http://127.0.0.1:8000`).

---

## Configuration

All settings are defined in `app/settings.py` and documented in `.env.example`.

| Variable | Default (`.env.example`) | Description |
| --- | --- | --- |
| `APP_ENV` | `development` | Set to `production` to enforce strict secret checks and disable mock admin routes. |
| `DEMO_MODE` | `true` | Enables `/demo/*` endpoints and `is_demo` trips. |
| `LOG_LEVEL` | `INFO` | Application log level. |
| `FLIGHT_PROVIDER` | `fake` | `fake` or `mock_airline` (`duffel_test` is disabled and fails fast). |
| `FLIGHT_STATUS_PROVIDER` | `fake` | `fake` or `aeroapi` (`aeroapi` requires `AEROAPI_API_KEY`). |
| `BUS_PROVIDER` | `fake` | `fake` only (buses are mock data only). |
| `APPROVAL_TTL_SECONDS` | `600` | Seconds before an unapproved option set expires. |
| `PROVIDER_TIMEOUT_SECONDS` | `130` | HTTP timeout for provider booking calls. |
| `STALE_BOOKING_THRESHOLD_SECONDS` | `180` | Must be strictly greater than `PROVIDER_TIMEOUT_SECONDS`. |
| `LEASE_TTL_SECONDS` | `180` | Must be strictly greater than `PROVIDER_TIMEOUT_SECONDS`. |
| `MAX_UNKNOWN_STATUS_CHECKS` | `3` | Reconciliation lookup attempts before flagging `manual_review_required`. |
| `MAX_PAYMENT_SETTLEMENT_ATTEMPTS` | `3` | Max retry attempts for deferred payment capture/release/refund. |
| `MOCK_AIRLINE_BASE_URL` | `http://mock_airline:8090` | Use `http://localhost:8090` when running outside Docker. |
| `MOCK_AIRLINE_ADMIN_ENABLED` | `false` | Enables `/admin/faults`, `/admin/reset`, and `/admin/stats` on `mock_airline`. Must be `false` in production. |
| `POSTGRES_PORT` | `5433` | Host port mapped by Docker Compose for Postgres. |
| `REDIS_PORT` | `6379` | Host port mapped by Docker Compose for Redis. |
| `DATABASE_URL` | `postgresql+psycopg://travel:travel@localhost:5433/travel_recovery` | SQLAlchemy/Alembic Postgres DSN. |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis connection URL. |
| `REDIS_QUEUE_KEY` | `travel:jobs` | Redis list key used for worker jobs. |
| `WEBHOOK_HMAC_SECRET` | placeholder | Secret for verifying `x-webhook-signature`. Must be non-placeholder and ≥ 16 chars in production. |
| `SESSION_SECRET` | placeholder | Session secret. Must be non-placeholder and ≥ 16 chars in production. |
| `RATE_LIMIT_REQUESTS_PER_MINUTE` | `60` | Per-IP, per-path fixed-window limit. |
| `CORS_ORIGINS` | `http://localhost:3000,http://127.0.0.1:3000` | Comma-separated origins (`*` is rejected at startup). |
| `BACKEND_INTERNAL_URL` | `http://127.0.0.1:8000` | Target used by Next.js `/api/*` rewrites (`http://api:8000` inside Compose). |
| `GROQ_API_KEY` | *(empty)* | Optional. Enables LangGraph + Groq preference parsing and explanations. |
| `GROQ_MODEL` | `llama-3.3-70b-versatile` | Groq model name. |
| `TELEGRAM_BOT_TOKEN` | *(empty)* | Optional. Enables Telegram notifier and long-polling approval handler in the worker. |
| `TELEGRAM_POLL_TIMEOUT_SECONDS` | `25` | Telegram `getUpdates` long-poll timeout. |
| `AEROAPI_API_KEY` | *(empty)* | Optional. Enables FlightAware AeroAPI v4 polling adapter. |
| `AEROAPI_POLL_INTERVAL_SECONDS` | `300` | AeroAPI polling interval. |

---

## API Endpoints

All timestamps returned by the API include both UTC (`*_utc`) and IST (`*_ist`) strings. Public booking and timeline responses omit internal fields such as idempotency keys, lease metadata, payment refs, version numbers, and raw errors.

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Service status, Redis ping, active providers, and optional integration flags. |
| `POST` | `/trips` | Create a trip with recovery rules (`201 Created`). Sets `tdra_demo_session` cookie when `is_demo: true`. |
| `GET` | `/trips/{trip_id}` | Fetch trip, rules, and booking attempts (session-checked for demo trips). |
| `GET` | `/trips/{trip_id}/timeline` | Fetch sanitized append-only audit timeline events in IST/UTC. |
| `POST` | `/webhooks/flight-status` | Ingest flight status event (`202 Accepted`). Requires `x-webhook-signature: sha256=<hex>`. |
| `GET` | `/demo/trips` | List demo trips belonging to the current `tdra_demo_session` cookie / `x-demo-session` header. |
| `POST` | `/demo/trips/{trip_id}/cancel` | Simulate a flight cancellation for a demo trip (`202 Accepted`). |
| `POST` | `/demo/trips/{trip_id}/bookings/{booking_id}/approve` | Approve a ranked mock option (`option_id`) for a demo trip. |
| `POST` | `/demo/trips/{trip_id}/disruptions/{disruption_id}/retry` | Queue a new recovery attempt after a settled `FAILED` or `EXPIRED` booking (`202 Accepted`). |

### Signing the Webhook

Compute an HMAC-SHA256 over the raw request body using `WEBHOOK_HMAC_SECRET` and send it as:

```text
x-webhook-signature: sha256=<lowercase_hex_digest>
```

---

## Mock Airline Fault Injection

To exercise timeout, reconciliation, price-change, and rejection flows against `mock_airline`:

1. Set `FLIGHT_PROVIDER=mock_airline` and `MOCK_AIRLINE_ADMIN_ENABLED=true`.
   *(In Docker Compose, pass these when launching or adjust `.env` / Compose `environment:` overrides as needed; `mock_airline` exposes port `8090` on the internal network only.)*
2. Configure a fault via `POST /admin/faults`:

   Supported `mode` values: `normal`, `timeout`, `late_success`, `rejection`, `price_change`, `sold_out`, `still_unknown`, `not_found_definitive`, `slow_success`.

   ```json
   {
     "offer_id": "ma_6e_301",
     "mode": "late_success",
     "delay_seconds": 0,
     "detail": "Simulated timeout followed by upstream confirmation"
   }
   ```

3. Use `GET /admin/stats` to verify `book_calls` (ensuring `POST /v1/orders` is never duplicated) and `POST /admin/reset` to restore default offers (`ma_6e_301`, `ma_ai_804`, `ma_uk_912`).

---

## Testing & Linting

**Backend:**

```bash
uv run pytest
uv run ruff check .
```

**Frontend (`web/`):**

```bash
cd web
npm run lint    # tsc --noEmit
npm test        # node --experimental-strip-types --test tests/timeline.test.ts
npm run build
```

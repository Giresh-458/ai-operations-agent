# Deployment and Security Guide

This repository is a portfolio/demo application. The controls below reduce common risks; they do not constitute a compliance-certified production system.

## 1. Security and operational boundaries

- **API authentication:** Operational API routes require a bearer token of at least 32 characters. `API_ACCESS_TOKENS` optionally maps individual tokens to user IDs or `{"user_id":"alice","role":"operator"}` identities. Operators see only their own tasks; admins see all tasks. Approval requires an admin identity other than the task's creator (set `ALLOW_SELF_APPROVAL=true` only for a single-operator demo); the creator or an admin may reject. An identity object may include `"expires_at"` (ISO 8601) to retire its token automatically; `role=admin` is required for the shared database explorer. `API_ACCESS_TOKEN` is a privileged compatibility/admin token for the built-in UI and must not be distributed to ordinary users. This is manual token management, not OIDC/SSO.
- **Secrets:** Never commit `.env`, provider keys, database passwords, or production tokens. User-entered LLM keys are held in process-local memory while a task runs; this is not suitable for multi-worker deployments or a managed secrets service.
- **Database exposure:** The production Compose file does not publish PostgreSQL's port and keeps services on an internal Docker network.
- **Transport security:** The Compose ports bind to loopback. Use the bundled Caddy HTTPS proxy (section 3) or your own reverse proxy before remote use.
- **Request safety:** Parameter validation and heuristic PII/prompt-injection checks are defense-in-depth, not complete detection or authorization. Do not submit real customer data.
- **Audit trail:** Database audit rows are useful for debugging, but are not immutable or compliance-grade.
- **Database setup:** The application applies Alembic migrations before startup and does not seed demo records in production. Review each migration against a staging copy before deployment.
- **Backups:** The production stack writes a `pg_dump` backup every day (section 2, *Backups and restore*). Backups stay on the same host until you copy them elsewhere.

## 2. Production Docker deployment (VPS / cloud VM)

### Prerequisites

Install Docker Engine and the Docker Compose plugin, then clone the repository:

```bash
git clone https://github.com/Giresh-458/ai-operations-agent.git
cd ai-operations-agent
```

### Configure secrets

Create a local `.env` file (it is excluded from the Docker build context and Git):

```bash
POSTGRES_USER=operations_agent
POSTGRES_PASSWORD=<a-long-random-database-password>
POSTGRES_DB=operations_agent
API_ACCESS_TOKEN=<a-random-admin-secret-at-least-32-characters>
# Optional: JSON object mapping individual random tokens to user IDs/roles.
API_ACCESS_TOKENS=
CORS_ORIGINS=https://your-ui-domain.example
OPENAI_API_KEY=
OPENAI_MODEL=gpt-4o-mini
GROQ_MODEL=openai/gpt-oss-120b
LANGCHAIN_TRACING_V2=false
LANGCHAIN_API_KEY=
LANGCHAIN_PROJECT=AIOpsAgent
ALLOW_OFFLINE_MODE=false
```

Generate secrets instead of copying the placeholders. For example:

```bash
openssl rand -hex 32
```

Use one generated value for `POSTGRES_PASSWORD` and a separate generated value for the privileged `API_ACCESS_TOKEN`. Do not give the privileged token to ordinary users. For scoped users, set `API_ACCESS_TOKENS` to a JSON object mapping each long random token to a user ID (operator role) or an object such as `{"user_id":"alice","role":"operator"}`; reserve `role=admin` for trusted administrators. Rotate/revoke tokens by updating deployment secrets and restarting the service. Set `CORS_ORIGINS` to the exact browser origins that need access; do not use a wildcard. The Streamlit UI receives `API_ACCESS_TOKEN` as `BACKEND_API_TOKEN` through Compose. Provider API keys can be entered at runtime in the UI or supplied through the environment. Keep `ALLOW_OFFLINE_MODE=false` outside isolated local tests; otherwise deterministic mock intent parsing could execute demo database operations without a real provider credential.

### Launch and verify

```bash
docker compose -f docker-compose.prod.yml config
docker compose -f docker-compose.prod.yml up -d --build
docker compose -f docker-compose.prod.yml ps
docker compose -f docker-compose.prod.yml logs --tail=100 web ui maintenance backup
```

The stack runs `db`, `web` (API), `ui` (Streamlit), `maintenance` (scheduled jobs) and `backup`. The backend, UI and backup services define health checks; confirm they report healthy before routing external traffic. The API liveness endpoint is `/health`; `/ready` checks database connectivity. `backup` turns unhealthy when no backup newer than one interval plus an hour exists.

### Runtime settings

| Variable | Default | Purpose |
|---|---|---|
| `LOG_LEVEL` | `INFO` | Application log level (`DEBUG`, `INFO`, `WARNING`, `ERROR`). Logs go to stdout; failures are logged with tracebacks, and SQL parameter values are hidden from error messages. |
| `LLM_TIMEOUT_SECONDS` | `30` | Timeout for each provider chat/embedding call. A knowledge query can make several calls, so keep client timeouts above this value. |
| `LLM_MAX_RETRIES` | `1` | Provider client retries per call. |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` | `5` / `10` | SQLAlchemy connection pool (PostgreSQL). Connections are validated before use. |
| `CHECKPOINT_POOL_MAX_SIZE` | `4` | Connection pool for LangGraph checkpoints. Broken connections (for example after a PostgreSQL restart) are replaced automatically. |
| `TASK_DEADLINE_SECONDS` | `90` | Wall-clock budget for one task run; provider calls are shortened or skipped to finish in time. Keep it below client timeouts (the Streamlit UI waits 120s). |
| `ALLOW_SELF_APPROVAL` | `false` | When `false`, a task's creator cannot approve it. The production UI uses the shared `API_ACCESS_TOKEN`, so approvers must enter their own admin token in the approval card. |
| `GROQ_API_KEY` | empty | Server-side Groq key; when empty, Groq requests need a key from the UI. |
| `RATE_LIMIT_PER_MINUTE` / `RATE_LIMIT_TASKS_PER_MINUTE` / `RATE_LIMIT_PROVIDER_VALIDATION_PER_MINUTE` | `300` / `60` / `10` | Per-identity limits (0 disables). The built-in UI shares one identity across all its users. |
| `RATE_LIMIT_BACKEND` | `database` in the production Compose file (`memory` otherwise) | `database` shares counters through PostgreSQL so all workers and replicas enforce one limit; `memory` counts per process. |
| `HSTS_MAX_AGE_SECONDS` | `0` | Sends `Strict-Transport-Security` from the API when above 0. Enable only when the API is reachable exclusively over HTTPS (the bundled proxy already sends it). |
| `GRACEFUL_SHUTDOWN_SECONDS` | `20` | On SIGTERM the API stops accepting connections and lets in-flight requests finish for this long. Keep it below the container stop timeout (Docker's default is 10s; raise `stop_grace_period` in Compose if you raise this). |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Proxy addresses whose `X-Forwarded-*` headers uvicorn trusts. Rate limiting is per identity, not per IP, so the default is safe; widen it only if you start using client IPs. |

**Request tracing.** Every response carries an `X-Request-ID` header, and every log line written while serving that request includes the same ID (`[app.access] [<id>] GET /tasks -> 200 in 12.3 ms`). Send your own `X-Request-ID` (8-64 characters of `A-Z a-z 0-9 . _ -`) to correlate with an upstream system; invalid values are replaced. Access logs record the path only, never the query string, and skip `/health` and `/ready`.

The API sets `X-Content-Type-Options`, `X-Frame-Options` and `Referrer-Policy` on every response, plus a strict Content-Security-Policy on the static dashboard. The Streamlit UI is served by Streamlit itself; the bundled proxy adds the same headers and HSTS to it.

### Scheduled maintenance

The `maintenance` service runs these jobs every `MAINTENANCE_INTERVAL_MINUTES` (default 15):

| Job | Setting (default) | Effect |
|---|---|---|
| Recover stuck tasks | `STUCK_TASK_MINUTES` (30) | Tasks left in progress by a crash, restart or lost connection are marked `FAILED`, with a message pointing to the audit log, because an operation may already have been applied. |
| Expire approvals | `APPROVAL_EXPIRY_HOURS` (72, `0` disables) | Tasks waiting longer for a decision are rejected without running; held sensitive values are deleted. |
| Retention purge | `TASK_RETENTION_DAYS` (90, `0` disables), at most daily | Finished tasks older than this are deleted with their audit logs, idempotency keys and LangGraph checkpoints. Tasks waiting for approval are kept. |
| Prune rate-limit counters | always | Deletes expired counters of the database rate limiter. |

A failing job is logged and retried on the next pass. Every job can also be run by hand, with `--dry-run` where it changes tasks:

```bash
docker compose -f docker-compose.prod.yml exec maintenance python scripts/maintenance.py recover-stuck --older-than-minutes 30 --dry-run
docker compose -f docker-compose.prod.yml exec maintenance python scripts/maintenance.py expire-approvals --older-than-hours 72 --dry-run
docker compose -f docker-compose.prod.yml exec maintenance python scripts/maintenance.py purge --older-than-days 90 --dry-run
```

### Backups and restore

The `backup` service writes a `pg_dump` custom-format file to the `backups` volume every `BACKUP_INTERVAL_HOURS` (default 24) and on start, and keeps `BACKUP_RETENTION_DAYS` (default 14) of them. Old backups are deleted only after a new backup succeeds. Check the latest backups and copy them off the host, for example from a nightly job:

```bash
docker compose -f docker-compose.prod.yml logs --tail=5 backup
docker compose -f docker-compose.prod.yml cp backup:/backups ./backups-copy
```

Restore drill (into a scratch database, leaving the live one untouched):

```bash
docker compose -f docker-compose.prod.yml exec backup sh -c 'psql -d postgres -c "CREATE DATABASE restore_check"'
docker compose -f docker-compose.prod.yml exec backup sh -c 'pg_restore --no-owner -d restore_check "$(ls -1t /backups/*.dump | head -1)"'
docker compose -f docker-compose.prod.yml exec backup sh -c 'psql -d restore_check -c "SELECT count(*) FROM tasks"'
docker compose -f docker-compose.prod.yml exec backup sh -c 'psql -d postgres -c "DROP DATABASE restore_check"'
```

To recover the live database, stop `web`, `ui` and `maintenance`, then restore the chosen file and start them again (migrations run on start):

```bash
docker compose -f docker-compose.prod.yml stop web ui maintenance
docker compose -f docker-compose.prod.yml exec backup sh -c 'pg_restore --clean --if-exists --no-owner -d "$PGDATABASE" /backups/<file>.dump'
docker compose -f docker-compose.prod.yml up -d
```

Container logs are rotated by the production Compose file (10 MB x 5 files per service). The application image runs as an unprivileged user (UID 10001).

### Dependencies

`requirements.txt` is a fully pinned lock generated from `requirements.in`. To upgrade, edit `requirements.in` and regenerate:

```bash
uv pip compile requirements.in --universal --python-version 3.11 -o requirements.txt
```

Run the test suite against SQLite and PostgreSQL before deploying an upgraded lock.

## 3. Reverse proxy and HTTPS

Do not expose ports 8080 or 8501 directly to the public internet; the Compose file binds both to loopback. The production Compose file includes an optional Caddy proxy (`deploy/Caddyfile`) that obtains and renews certificates automatically, redirects HTTP to HTTPS, proxies Streamlit's WebSocket, and adds HSTS and security headers. Point two DNS names at the host, open ports 80 and 443, and start it with the `https` profile:

```bash
# .env
UI_DOMAIN=ops.example.com
API_DOMAIN=api.ops.example.com
CORS_ORIGINS=https://ops.example.com

docker compose -f docker-compose.prod.yml --profile https up -d --build
```

To use your own proxy instead, terminate HTTPS and proxy to `127.0.0.1:8501` (allowing WebSocket upgrades) and `127.0.0.1:8080`, and set `CORS_ORIGINS` to the exact browser origin(s) that call the API.

## 4. Before any real-world deployment

Already in place: scoped bearer tokens with per-task ownership, Alembic migrations, request-level idempotency keys, pooled and self-healing database connections, bounded provider calls with a per-task deadline, separation of duties for approvals, shared per-identity rate limits, security headers and an HTTPS proxy, scheduled stuck-task recovery, approval expiry and retention, daily backups with a documented restore drill, dependency audits and image vulnerability scans in CI, structured failure logging, and health/readiness probes. Still required before handling real data:

- Replace manually managed bearer tokens with an identity provider (OIDC/SSO) if multiple organisations or many users need access.
- Move provider credentials to a proper secrets manager and replace process-local key storage.
- Copy backups off the host on a schedule, run the restore drill regularly, and add monitoring/alerting on the health endpoints, the `backup` health check and error logs.
- Decide how operators review tasks marked `FAILED` by `recover-stuck`; mutation tools themselves are not idempotent below the request-level key, so an interrupted operation may already have been applied.
- Expand adversarial security tests and RAG evaluation datasets; verify groundedness and refusal behavior against a reviewed test set.
- Review data retention and PII handling before using real customer information.
- Load-test the exact deployment image, and rebuild it regularly so Debian security updates are applied (the Dockerfile upgrades packages at build time).

Do not interpret passing CI smoke tests as proof of production readiness.

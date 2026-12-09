import logging
from contextlib import asynccontextmanager

from app.config import settings

_log_level = logging.getLevelName(settings.LOG_LEVEL.strip().upper())
logging.basicConfig(
    level=_log_level if isinstance(_log_level, int) else logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] [%(request_id)s] %(message)s",
)
from app.observability import install_request_id_logging, request_context_middleware

install_request_id_logging()
logger = logging.getLogger("app")

from fastapi import FastAPI, Request
from app.api.routes import router
from app.agent.graph import close_checkpointer
from app.database import engine
from fastapi.staticfiles import StaticFiles
from fastapi.responses import RedirectResponse, JSONResponse
from fastapi.openapi.utils import get_openapi
import os
import math
import secrets
import json
from datetime import datetime, timezone
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool
from app.rate_limit import get_rate_limiter

# pgvector is available in PostgreSQL deployments, while SQLite is used by tests.
if engine.dialect.name == "postgresql":
    with engine.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))

# Demo fixtures are seeded explicitly by local/dev scripts, never during API startup.

if settings.ALLOW_OFFLINE_MODE:
    logger.warning(
        "ALLOW_OFFLINE_MODE is enabled: requests without a provider key use deterministic "
        "mock intent parsing that can still execute database tools. Use only with demo data."
    )

from fastapi.middleware.cors import CORSMiddleware


@asynccontextmanager
async def lifespan(_app: FastAPI):
    yield
    close_checkpointer()
    engine.dispose()


app = FastAPI(title="AI Operations Automation Agent", version="1.0.0", lifespan=lifespan)


def custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(title=app.title, version=app.version, routes=app.routes)
    schema.setdefault("components", {}).setdefault("securitySchemes", {})["BearerAuth"] = {
        "type": "http", "scheme": "bearer", "bearerFormat": "API token"
    }
    for path, operations in schema.get("paths", {}).items():
        if path in {"/health", "/ready"}:
            continue
        for operation in operations.values():
            if isinstance(operation, dict):
                operation["security"] = [{"BearerAuth": []}]
    app.openapi_schema = schema
    return app.openapi_schema


app.openapi = custom_openapi


_PUBLIC_PATHS = {"/", "/health", "/ready", "/docs", "/openapi.json", "/redoc", "/app"}


def _legacy_token_matches(supplied: str) -> bool:
    configured_token = settings.API_ACCESS_TOKEN
    return bool(
        configured_token
        and len(configured_token) >= 32
        and not configured_token.lower().startswith("replace_")
        and secrets.compare_digest(supplied, "Bearer " + configured_token)
    )


_LEGACY_PRINCIPAL = {"actor_id": "operator", "role": "admin", "scoped": False}


def _parse_expiry(value) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("expires_at must be an ISO 8601 string")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _authenticate(request: Request) -> tuple[dict | None, JSONResponse | None]:
    """Resolve the bearer token to a principal, or return the error response."""
    # Prefer explicitly configured per-user tokens. Values may be a user ID string
    # or {"user_id": "...", "role": "operator|admin", "expires_at": "<ISO 8601>"}.
    # Compare secrets in constant time.
    token_map = {}
    if settings.API_ACCESS_TOKENS:
        try:
            parsed = json.loads(settings.API_ACCESS_TOKENS)
            if isinstance(parsed, dict):
                token_map = parsed
        except (TypeError, json.JSONDecodeError):
            return None, JSONResponse(status_code=503, content={"detail": "API_ACCESS_TOKENS must be a valid JSON object"})

    supplied = request.headers.get("Authorization", "")
    if token_map:
        if any(not isinstance(token, str) or len(token) < 32 for token in token_map):
            return None, JSONResponse(status_code=503, content={"detail": "Every API_ACCESS_TOKENS key must be at least 32 characters"})
        principal = None
        for token, identity in token_map.items():
            if secrets.compare_digest(supplied, "Bearer " + token):
                principal = identity
                break
        if principal is None:
            # Keep the dedicated legacy token as a privileged operator/admin token
            # for the built-in UI. Do not distribute it to ordinary users.
            if _legacy_token_matches(supplied):
                return _LEGACY_PRINCIPAL, None
            return None, JSONResponse(status_code=401, content={"detail": "Authentication required"})
        expires_at = None
        if isinstance(principal, str):
            actor_id, role = principal, "operator"
        elif isinstance(principal, dict):
            actor_id, role = principal.get("user_id"), principal.get("role", "operator")
            try:
                expires_at = _parse_expiry(principal.get("expires_at"))
            except ValueError:
                return None, JSONResponse(status_code=503, content={"detail": "Invalid API_ACCESS_TOKENS expires_at value"})
        else:
            return None, JSONResponse(status_code=503, content={"detail": "Invalid API_ACCESS_TOKENS principal"})
        if not isinstance(actor_id, str) or not actor_id.strip() or role not in {"operator", "admin"}:
            return None, JSONResponse(status_code=503, content={"detail": "Invalid API_ACCESS_TOKENS principal"})
        if expires_at is not None and datetime.now(timezone.utc) >= expires_at:
            return None, JSONResponse(status_code=401, content={"detail": "API token has expired"})
        return {"actor_id": actor_id.strip(), "role": role, "scoped": True}, None

    # Backwards-compatible single-operator mode. This shared token is not multi-user auth.
    configured_token = settings.API_ACCESS_TOKEN
    if (
        not configured_token
        or configured_token.lower().startswith("replace_")
        or len(configured_token) < 32
    ):
        return None, JSONResponse(status_code=503, content={"detail": "Configure API_ACCESS_TOKEN or API_ACCESS_TOKENS"})
    if not secrets.compare_digest(supplied, "Bearer " + configured_token):
        return None, JSONResponse(status_code=401, content={"detail": "Authentication required"})
    return _LEGACY_PRINCIPAL, None


def _rate_limit_buckets(request: Request) -> list[tuple[str, int]]:
    buckets = [("all", settings.RATE_LIMIT_PER_MINUTE)]
    if request.method == "POST" and request.url.path == "/tasks":
        buckets.append(("create_task", settings.RATE_LIMIT_TASKS_PER_MINUTE))
    elif request.method == "POST" and request.url.path == "/validate_provider":
        # Every validation makes a paid call to the provider.
        buckets.append(("validate_provider", settings.RATE_LIMIT_PROVIDER_VALIDATION_PER_MINUTE))
    return buckets


@app.middleware("http")
async def require_api_token(request: Request, call_next):
    path = request.url.path
    public_path = path in _PUBLIC_PATHS or path.startswith("/app/")
    if public_path or request.method == "OPTIONS":
        return await call_next(request)

    principal, error = _authenticate(request)
    if error is not None:
        return error

    limiter = get_rate_limiter(settings.RATE_LIMIT_BACKEND)
    for bucket, limit in _rate_limit_buckets(request):
        if limit <= 0:
            continue
        # The database backend does blocking I/O; keep it off the event loop.
        retry_after = await run_in_threadpool(limiter.check, principal["actor_id"], bucket, limit)
        if retry_after is not None:
            return JSONResponse(
                status_code=429,
                content={"detail": "Rate limit exceeded; retry later."},
                headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
            )

    request.state.actor_id = principal["actor_id"]
    request.state.actor_role = principal["role"]
    request.state.enforce_task_ownership = principal["scoped"]
    request.state.is_admin = principal["role"] == "admin"
    return await call_next(request)


# The static dashboard is same-origin only and uses no inline scripts or
# third-party resources, so it gets a strict policy. Swagger UI (/docs) loads
# its assets from a CDN and is left without a CSP.
_DASHBOARD_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; font-src 'self'; connect-src 'self'; object-src 'none'; "
    "base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    path = request.url.path
    if path == "/" or path == "/app" or path.startswith("/app/"):
        response.headers.setdefault("Content-Security-Policy", _DASHBOARD_CSP)
    if settings.HSTS_MAX_AGE_SECONDS > 0:
        response.headers.setdefault(
            "Strict-Transport-Security", f"max-age={settings.HSTS_MAX_AGE_SECONDS}; includeSubDomains"
        )
    return response


app.add_middleware(
    CORSMiddleware,
    allow_origins=[origin.strip() for origin in settings.CORS_ORIGINS.split(",") if origin.strip()],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-Request-ID"],
    # Without this, browser JavaScript cannot read the correlation ID from responses.
    expose_headers=["X-Request-ID"],
)

app.include_router(router)

# Registered last so it is the outermost middleware and also tags 401/429 responses.
app.middleware("http")(request_context_middleware)


@app.get("/ready", include_in_schema=True)
def readiness_check():
    """Readiness probe: verify the database is reachable before receiving traffic."""
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception:
        return JSONResponse(status_code=503, content={"status": "not_ready", "detail": "Database unavailable"})
    return {"status": "ready"}


if os.path.exists("frontend"):
    app.mount("/app", StaticFiles(directory="frontend", html=True), name="frontend")

    @app.get("/")
    def read_root():
        return RedirectResponse(url="/app/index.html")
else:
    @app.get("/")
    def read_root():
        return {"message": "AI Operations Automation Agent API"}


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", 8080))
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=port,
        # Behind the Caddy proxy: trust X-Forwarded-* only from the private Docker network.
        proxy_headers=True,
        forwarded_allow_ips=os.getenv("FORWARDED_ALLOW_IPS", "127.0.0.1"),
        # Let in-flight requests finish on SIGTERM before the container is killed.
        timeout_graceful_shutdown=int(os.getenv("GRACEFUL_SHUTDOWN_SECONDS", "20")),
        # uvicorn's own access log is replaced by the request-ID aware one in app.observability.
        access_log=False,
    )

"""Request correlation and access logging.

Every response carries an ``X-Request-ID`` header and every log line emitted while
handling a request includes the same ID, so one failing request can be traced
across the API, the agent graph and the database layer.
"""
import contextvars
import logging
import re
import time
import uuid

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")

# Accept a caller-supplied ID (e.g. from the reverse proxy) only if it is short and
# log-safe; anything else is replaced so clients cannot inject log lines.
_SAFE_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{8,64}$")

# Probes fire every few seconds and would drown out real traffic.
_QUIET_PATHS = {"/health", "/ready"}

access_logger = logging.getLogger("app.access")


def install_request_id_logging() -> None:
    """Stamp ``request_id`` on every log record at creation time.

    A record factory (rather than a handler filter) guarantees the attribute exists no
    matter which handler or logger emits the record, so a ``%(request_id)s`` format can
    never raise KeyError. Safe to call more than once.
    """
    previous = logging.getLogRecordFactory()
    if getattr(previous, "_adds_request_id", False):
        return

    def factory(*args, **kwargs):
        record = previous(*args, **kwargs)
        record.request_id = request_id_var.get()
        return record

    factory._adds_request_id = True
    logging.setLogRecordFactory(factory)


def resolve_request_id(supplied: str | None) -> str:
    # fullmatch, not match: "$" would accept a trailing newline.
    if supplied and _SAFE_REQUEST_ID.fullmatch(supplied):
        return supplied
    return uuid.uuid4().hex


async def request_context_middleware(request, call_next):
    """Outermost middleware: assign the ID, time the request, write one access-log line."""
    request_id = resolve_request_id(request.headers.get("X-Request-ID"))
    token = request_id_var.set(request_id)
    started = time.perf_counter()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        response.headers["X-Request-ID"] = request_id
        return response
    finally:
        try:
            if request.url.path not in _QUIET_PATHS:
                # Path only: query strings can carry identifiers or secrets.
                access_logger.info(
                    "%s %s -> %s in %.1f ms",
                    request.method,
                    request.url.path,
                    status_code,
                    (time.perf_counter() - started) * 1000,
                )
        finally:
            # Always restore the context, even if a log handler raises.
            request_id_var.reset(token)

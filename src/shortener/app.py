"""Application factory.

Everything the app needs is constructed here and hung off ``app.state``, so a
test can build an app with an in-memory repository and a custom ``Settings``
without touching the environment.
"""

from __future__ import annotations

import logging
import time
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .api import api_router, client_identity, root_router, shortener_error_handler
from .config import Settings
from .errors import RateLimitedError, ShortenerError
from .metrics import MetricsRegistry
from .ratelimit import TokenBucketRateLimiter
from .service import ShortenerService
from .storage import InMemoryLinkRepository, LinkRepository, SqliteLinkRepository

DESCRIPTION = """
A URL shortener with custom aliases, expiry, idempotent creation, privacy-preserving
click analytics, and operational endpoints.

Built as the engineering output of an agentic SDLC orchestrator -- see the
`orchestrator` package and `docs/architecture.md`.
""".strip()


def build_repository(settings: Settings) -> LinkRepository:
    if settings.database_url == "memory://":
        return InMemoryLinkRepository()
    return SqliteLinkRepository(settings.sqlite_path)


def create_app(
    settings: Settings | None = None,
    repository: LinkRepository | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    repository = repository if repository is not None else build_repository(settings)

    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    logger = logging.getLogger("shortener")

    app = FastAPI(
        title="URL Shortener",
        version="1.0.0",
        description=DESCRIPTION,
        openapi_tags=[
            {"name": "links", "description": "Create, inspect and delete short links."},
            {"name": "redirect", "description": "Public redirect surface."},
            {"name": "ops", "description": "Liveness, readiness and metrics."},
        ],
    )

    app.state.settings = settings
    app.state.repository = repository
    app.state.service = ShortenerService(repository, settings)
    app.state.metrics = MetricsRegistry()
    app.state.rate_limiter = TokenBucketRateLimiter(
        capacity=settings.rate_limit_capacity,
        refill_per_second=settings.rate_limit_refill_per_second,
    )

    @app.middleware("http")
    async def observability_and_limits(request: Request, call_next):
        request_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:16]
        started = time.perf_counter()

        # Ops endpoints stay reachable while a client is being throttled --
        # rate limiting must never blind the monitoring system.
        exempt = request.url.path in {"/healthz", "/readyz", "/metrics"}
        if settings.rate_limit_enabled and not exempt:
            allowed, retry_after = app.state.rate_limiter.check(client_identity(request))
            if not allowed:
                app.state.metrics.inc("shortener_rate_limited_total")
                error = RateLimitedError("rate limit exceeded", retry_after=retry_after)
                response = JSONResponse(
                    status_code=error.status_code,
                    content=error.to_payload(),
                    headers={"Retry-After": str(max(1, int(retry_after) + 1))},
                )
                response.headers["X-Request-ID"] = request_id
                return response

        try:
            response = await call_next(request)
        except ShortenerError as exc:  # pragma: no cover - handler catches these first
            response = shortener_error_handler(request, exc)

        elapsed = time.perf_counter() - started
        response.headers["X-Request-ID"] = request_id
        app.state.metrics.inc(
            "shortener_requests_total",
            method=request.method,
            status=str(response.status_code),
        )
        app.state.metrics.observe("shortener_request_seconds", elapsed)
        logger.info(
            "request_id=%s method=%s path=%s status=%s duration_ms=%.2f",
            request_id,
            request.method,
            request.url.path,
            response.status_code,
            elapsed * 1000,
        )
        return response

    app.add_exception_handler(ShortenerError, shortener_error_handler)

    # Order matters: the catch-all "/{code}" redirect route must be registered
    # after the "/api/v1/..." and ops routes or it would shadow them.
    app.include_router(api_router)
    app.include_router(root_router)

    return app


app = create_app  # convenience alias for `uvicorn shortener.app:app` factory mode

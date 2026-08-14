"""HTTP layer.

Thin by design: translate request -> service call -> response, and map domain
errors onto status codes. No business rules here.
"""

from __future__ import annotations

import time

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse

from .errors import RateLimitedError, ShortenerError
from .models import (
    CreateLinkRequest,
    HealthResponse,
    LinkResponse,
    ReadinessResponse,
    StatsResponse,
)
from .service import ShortenerService

VERSION = "1.0.0"


def get_service(request: Request) -> ShortenerService:
    return request.app.state.service


def get_settings(request: Request):
    return request.app.state.settings


def get_metrics(request: Request):
    return request.app.state.metrics


def client_identity(request: Request) -> str:
    """Identity used for rate limiting.

    Behind a proxy the socket peer is the proxy, so ``X-Forwarded-For``'s first
    hop is preferred. That header is client-controllable, so this is only sound
    when a trusted proxy overwrites it -- flagged in the limitations doc.
    """
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


api_router = APIRouter(prefix="/api/v1", tags=["links"])
root_router = APIRouter()


@api_router.post(
    "/links",
    response_model=LinkResponse,
    status_code=201,
    summary="Create a short link",
)
def create_link(
    payload: CreateLinkRequest,
    response: Response,
    service: ShortenerService = Depends(get_service),
    settings=Depends(get_settings),
    metrics=Depends(get_metrics),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> LinkResponse:
    link = service.create_link(payload, idempotency_key=idempotency_key)
    metrics.inc("shortener_links_created_total")
    response.headers["Location"] = f"{settings.base_url}/{link.code}"
    return LinkResponse.from_link(link, settings.base_url)


@api_router.get("/links/{code}", response_model=LinkResponse, summary="Fetch link metadata")
def get_link(
    code: str,
    service: ShortenerService = Depends(get_service),
    settings=Depends(get_settings),
) -> LinkResponse:
    return LinkResponse.from_link(service.get_link(code), settings.base_url)


@api_router.delete("/links/{code}", status_code=204, summary="Soft-delete a link")
def delete_link(
    code: str,
    service: ShortenerService = Depends(get_service),
    metrics=Depends(get_metrics),
) -> Response:
    service.delete_link(code)
    metrics.inc("shortener_links_deleted_total")
    return Response(status_code=204)


@api_router.get(
    "/links/{code}/stats",
    response_model=StatsResponse,
    summary="Click analytics for a link",
)
def link_stats(
    code: str,
    window_days: int = Query(default=30, ge=1, le=365),
    service: ShortenerService = Depends(get_service),
) -> StatsResponse:
    return service.stats(code, window_days=window_days)


@root_router.get("/healthz", response_model=HealthResponse, tags=["ops"], summary="Liveness")
def healthz(settings=Depends(get_settings)) -> HealthResponse:
    return HealthResponse(status="ok", service=settings.service_name, version=VERSION)


@root_router.get("/readyz", response_model=ReadinessResponse, tags=["ops"], summary="Readiness")
def readyz(service: ShortenerService = Depends(get_service)) -> ReadinessResponse:
    checks = service.readiness()
    healthy = all(value == "ok" for value in checks.values())
    return JSONResponse(
        status_code=200 if healthy else 503,
        content=ReadinessResponse(
            status="ready" if healthy else "degraded", checks=checks
        ).model_dump(),
    )


@root_router.get("/metrics", response_class=PlainTextResponse, tags=["ops"], summary="Metrics")
def metrics_endpoint(metrics=Depends(get_metrics)) -> PlainTextResponse:
    return PlainTextResponse(metrics.render_prometheus())


@root_router.get(
    "/{code}",
    tags=["redirect"],
    summary="Follow a short link",
    response_class=RedirectResponse,
    responses={
        302: {"description": "Redirect to the target URL"},
        404: {"description": "Unknown code"},
        410: {"description": "Expired or deleted"},
    },
)
def follow(
    code: str,
    request: Request,
    service: ShortenerService = Depends(get_service),
    metrics=Depends(get_metrics),
) -> Response:
    started = time.perf_counter()
    link = service.resolve(code)
    service.record_click(
        code,
        client_ip=client_identity(request),
        user_agent=request.headers.get("user-agent"),
        referrer=request.headers.get("referer"),
    )
    metrics.inc("shortener_redirects_total")
    metrics.observe("shortener_redirect_seconds", time.perf_counter() - started)
    # 302 (not 301): a permanent redirect is cached by browsers and would make
    # both analytics and later edits invisible.
    return RedirectResponse(
        url=link.target_url,
        status_code=302,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


def shortener_error_handler(request: Request, exc: ShortenerError) -> JSONResponse:
    headers = {}
    if isinstance(exc, RateLimitedError):
        headers["Retry-After"] = str(max(1, int(exc.retry_after) + 1))
    return JSONResponse(status_code=exc.status_code, content=exc.to_payload(), headers=headers)

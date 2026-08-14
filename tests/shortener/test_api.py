"""HTTP-level integration tests against the real ASGI app."""

from __future__ import annotations

from fastapi.testclient import TestClient

from shortener.app import create_app
from shortener.config import Settings


def create(client, url="https://example.com/page", **body):
    return client.post("/api/v1/links", json={"target_url": url, **body})


def test_create_returns_201_with_location(client):
    response = create(client)
    assert response.status_code == 201
    payload = response.json()
    assert payload["short_url"] == f"http://test.local/{payload['code']}"
    assert response.headers["Location"].endswith(payload["code"])
    assert payload["active"] is True


def test_redirect_is_302_and_records_a_click(client):
    code = create(client).json()["code"]
    redirect = client.get(f"/{code}")
    assert redirect.status_code == 302
    assert redirect.headers["location"] == "https://example.com/page"
    assert redirect.headers["cache-control"] == "no-store"

    stats = client.get(f"/api/v1/links/{code}/stats").json()
    assert stats["total_clicks"] == 1
    assert stats["unique_visitors"] == 1


def test_unknown_code_returns_404_with_error_envelope(client):
    response = client.get("/doesNotExist")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "link_not_found"


def test_deleted_link_returns_410(client):
    code = create(client).json()["code"]
    assert client.delete(f"/api/v1/links/{code}").status_code == 204
    gone = client.get(f"/{code}")
    assert gone.status_code == 410
    assert gone.json()["error"]["code"] == "link_gone"


def test_duplicate_alias_returns_409(client):
    assert create(client, alias="dup").status_code == 201
    conflict = create(client, "https://other.example", alias="dup")
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "alias_unavailable"


def test_unsafe_target_returns_422(client):
    response = create(client, "http://169.254.169.254/latest/meta-data/")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "unsafe_url"


def test_idempotency_key_replay(client):
    headers = {"Idempotency-Key": "abc123"}
    first = client.post("/api/v1/links", json={"target_url": "https://a.example"},
                        headers=headers)
    second = client.post("/api/v1/links", json={"target_url": "https://a.example"},
                         headers=headers)
    assert first.json()["code"] == second.json()["code"]


def test_idempotency_conflict_returns_409(client):
    headers = {"Idempotency-Key": "same-key"}
    client.post("/api/v1/links", json={"target_url": "https://a.example"}, headers=headers)
    conflict = client.post("/api/v1/links", json={"target_url": "https://b.example"},
                           headers=headers)
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "idempotency_conflict"


def test_stats_include_dense_daily_series(client):
    code = create(client).json()["code"]
    client.get(f"/{code}")
    stats = client.get(f"/api/v1/links/{code}/stats?window_days=7").json()
    assert len(stats["clicks_by_day"]) == 7
    assert sum(point["clicks"] for point in stats["clicks_by_day"]) == 1


def test_ops_endpoints(client):
    assert client.get("/healthz").json()["status"] == "ok"
    assert client.get("/readyz").json()["status"] == "ready"
    assert "shortener_requests_total" in client.get("/metrics").text


def test_request_id_is_echoed(client):
    response = client.get("/healthz", headers={"X-Request-ID": "trace-me"})
    assert response.headers["X-Request-ID"] == "trace-me"


def test_api_routes_are_not_shadowed_by_the_redirect_route(client):
    """`/{code}` is a catch-all; ordering bugs here break the whole API."""
    code = create(client).json()["code"]
    assert client.get(f"/api/v1/links/{code}").status_code == 200
    assert client.get("/healthz").status_code == 200


def test_rate_limiting_returns_429_with_retry_after():
    settings = Settings(
        database_url="memory://",
        rate_limit_enabled=True,
        rate_limit_capacity=2,
        rate_limit_refill_per_second=0.001,
    )
    client = TestClient(create_app(settings), follow_redirects=False)
    statuses = [create(client, f"https://example.com/{i}").status_code for i in range(5)]
    assert 429 in statuses
    limited = create(client, "https://example.com/last")
    assert limited.status_code == 429
    assert int(limited.headers["Retry-After"]) >= 1


def test_ops_endpoints_bypass_the_rate_limiter():
    settings = Settings(
        database_url="memory://",
        rate_limit_enabled=True,
        rate_limit_capacity=1,
        rate_limit_refill_per_second=0.001,
    )
    client = TestClient(create_app(settings), follow_redirects=False)
    for _ in range(5):
        create(client)
    assert client.get("/healthz").status_code == 200
    assert client.get("/metrics").status_code == 200


def test_openapi_document_is_generated(client):
    schema = client.get("/openapi.json").json()
    assert "/api/v1/links" in schema["paths"]
    assert "/{code}" in schema["paths"]

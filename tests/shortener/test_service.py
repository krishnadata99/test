"""Service-layer unit tests: lifecycle, aliases, idempotency, expiry."""

from __future__ import annotations

from datetime import timedelta

import pytest

from shortener.config import Settings
from shortener.errors import (
    AliasUnavailableError,
    CodeAllocationError,
    IdempotencyConflictError,
    LinkGoneError,
    LinkNotFoundError,
    ValidationError,
)
from shortener.models import CreateLinkRequest, utcnow
from shortener.service import ShortenerService
from shortener.storage import DuplicateCodeError, InMemoryLinkRepository


def request(url="https://example.com/x", **kwargs) -> CreateLinkRequest:
    return CreateLinkRequest(target_url=url, **kwargs)


def test_creates_and_resolves(service):
    link = service.create_link(request())
    assert service.resolve(link.code).target_url == "https://example.com/x"


def test_generated_codes_have_configured_length(service, settings):
    assert len(service.create_link(request()).code) == settings.code_length


def test_generated_codes_are_distinct(service):
    codes = {service.create_link(request(f"https://example.com/{i}")).code for i in range(50)}
    assert len(codes) == 50


def test_custom_alias(service):
    link = service.create_link(request(alias="my-link"))
    assert link.code == "my-link"


def test_duplicate_alias_conflicts(service):
    service.create_link(request(alias="taken"))
    with pytest.raises(AliasUnavailableError):
        service.create_link(request("https://other.example", alias="taken"))


@pytest.mark.parametrize("alias", ["ab", "x" * 33, "has space", "has/slash", "emoji✨"])
def test_invalid_aliases_rejected(service, alias):
    with pytest.raises(ValidationError):
        service.create_link(request(alias=alias))


@pytest.mark.parametrize("alias", ["api", "healthz", "metrics", "docs", "ADMIN"])
def test_reserved_aliases_rejected(service, alias):
    with pytest.raises(AliasUnavailableError):
        service.create_link(request(alias=alias))


def test_unknown_code_is_not_found(service):
    with pytest.raises(LinkNotFoundError):
        service.resolve("nosuch1")


def test_deleted_link_is_gone_not_missing(service):
    """404 vs 410 is a real distinction, so it gets a real test."""
    link = service.create_link(request())
    service.delete_link(link.code)
    with pytest.raises(LinkGoneError):
        service.resolve(link.code)


def test_double_delete_is_gone(service):
    link = service.create_link(request())
    service.delete_link(link.code)
    with pytest.raises(LinkGoneError):
        service.delete_link(link.code)


def test_delete_unknown_is_not_found(service):
    with pytest.raises(LinkNotFoundError):
        service.delete_link("nosuch1")


def test_expired_link_is_gone(service, repository):
    link = service.create_link(request(ttl_seconds=1))
    # Rewrite the stored row to the past rather than sleeping.
    from dataclasses import replace

    repository._links[link.code] = replace(link, expires_at=utcnow() - timedelta(seconds=1))
    with pytest.raises(LinkGoneError, match="expired"):
        service.resolve(link.code)


def test_ttl_above_maximum_rejected(service, settings):
    with pytest.raises(ValidationError, match="maximum"):
        service.create_link(request(ttl_seconds=settings.max_ttl_seconds + 1))


def test_idempotent_replay_returns_original(service):
    first = service.create_link(request(), idempotency_key="k1")
    second = service.create_link(request(), idempotency_key="k1")
    assert first.code == second.code


def test_idempotency_key_reuse_with_different_body_conflicts(service):
    service.create_link(request("https://a.example"), idempotency_key="k2")
    with pytest.raises(IdempotencyConflictError):
        service.create_link(request("https://b.example"), idempotency_key="k2")


def test_code_allocation_gives_up_cleanly(settings):
    """A saturated keyspace must surface as 503, never as an infinite loop."""

    class AlwaysCollides(InMemoryLinkRepository):
        def insert(self, link):
            raise DuplicateCodeError("collision")

    service = ShortenerService(AlwaysCollides(), settings)
    with pytest.raises(CodeAllocationError) as excinfo:
        service.create_link(request())
    assert excinfo.value.details["attempts"] == settings.max_code_allocation_attempts


def test_stats_survive_deletion(service):
    """Deleting a link must not destroy its audit trail."""
    link = service.create_link(request())
    service.record_click(link.code, client_ip="1.2.3.4", user_agent="curl/8", referrer=None)
    service.delete_link(link.code)
    assert service.stats(link.code).total_clicks == 1


def test_readiness_reports_storage_ok(service):
    assert service.readiness() == {"storage": "ok"}


def test_readiness_reports_storage_failure(settings):
    class BrokenRepo(InMemoryLinkRepository):
        def healthcheck(self):
            raise RuntimeError("disk on fire")

    checks = ShortenerService(BrokenRepo(), settings).readiness()
    assert checks["storage"].startswith("error:")


def test_default_ttl_applied_when_configured(repository):
    settings = Settings(database_url="memory://", default_ttl_seconds=3600)
    link = ShortenerService(repository, settings).create_link(request())
    assert link.expires_at is not None

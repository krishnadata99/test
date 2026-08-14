"""Application service: all URL-shortener business rules live here.

The HTTP layer (``api.py``) only translates requests and errors; it holds no
policy. That split is what lets the orchestrator's test agent exercise the full
behaviour without an HTTP stack.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from .codec import is_valid_alias, random_code
from .config import Settings
from .errors import (
    AliasUnavailableError,
    CodeAllocationError,
    IdempotencyConflictError,
    LinkGoneError,
    LinkNotFoundError,
    ValidationError,
)
from .models import CreateLinkRequest, Link, StatsResponse, utcnow
from .storage import DuplicateCodeError, LinkRepository
from .validation import UrlPolicy, normalize_and_validate
from . import analytics


class ShortenerService:
    def __init__(self, repository: LinkRepository, settings: Settings) -> None:
        self._repo = repository
        self._settings = settings
        self._url_policy = UrlPolicy(
            allowed_schemes=settings.allowed_schemes,
            max_url_length=settings.max_url_length,
            block_private_networks=settings.block_private_networks,
            blocked_hosts=settings.blocked_hosts,
        )

    # -- creation ---------------------------------------------------------

    def create_link(
        self,
        request: CreateLinkRequest,
        *,
        owner: str = "anonymous",
        idempotency_key: str | None = None,
    ) -> Link:
        target = normalize_and_validate(request.target_url, self._url_policy)

        if idempotency_key:
            existing = self._repo.find_by_idempotency_key(idempotency_key)
            if existing is not None:
                # Replay is only safe if the body matches; otherwise the client
                # has a bug and silently returning the old link would hide it.
                if existing.target_url != target:
                    raise IdempotencyConflictError(
                        "Idempotency-Key was reused with a different target_url",
                        details={"code": existing.code},
                    )
                return existing

        expires_at = self._resolve_expiry(request.ttl_seconds)

        if request.alias is not None:
            return self._create_with_alias(
                request.alias, target, expires_at, owner, idempotency_key
            )
        return self._create_with_generated_code(target, expires_at, owner, idempotency_key)

    def _resolve_expiry(self, ttl_seconds: int | None) -> datetime | None:
        ttl = ttl_seconds if ttl_seconds is not None else self._settings.default_ttl_seconds
        if ttl is None:
            return None
        if ttl < 1:
            raise ValidationError("ttl_seconds must be >= 1")
        if ttl > self._settings.max_ttl_seconds:
            raise ValidationError(
                f"ttl_seconds exceeds the maximum of {self._settings.max_ttl_seconds}",
                details={"max_ttl_seconds": self._settings.max_ttl_seconds},
            )
        return utcnow() + timedelta(seconds=ttl)

    def _create_with_alias(
        self,
        alias: str,
        target: str,
        expires_at: datetime | None,
        owner: str,
        idempotency_key: str | None,
    ) -> Link:
        if not is_valid_alias(
            alias,
            min_length=self._settings.min_alias_length,
            max_length=self._settings.max_alias_length,
        ):
            raise ValidationError(
                "alias must be 3-32 characters of [A-Za-z0-9_-]",
                details={"alias": alias},
            )
        if alias.lower() in self._settings.reserved_codes:
            raise AliasUnavailableError(
                "alias is reserved by the service", details={"alias": alias}
            )
        link = Link(
            code=alias,
            target_url=target,
            created_at=utcnow(),
            expires_at=expires_at,
            owner=owner,
            idempotency_key=idempotency_key,
        )
        try:
            return self._repo.insert(link)
        except DuplicateCodeError as exc:
            raise AliasUnavailableError(
                "alias is already in use", details={"alias": alias}
            ) from exc

    def _create_with_generated_code(
        self,
        target: str,
        expires_at: datetime | None,
        owner: str,
        idempotency_key: str | None,
    ) -> Link:
        """Allocate a random code, retrying on the (rare) collision.

        The retry is bounded: an unbounded loop would turn a saturated keyspace
        into a hang instead of a clear 503.
        """
        last_error: Exception | None = None
        for _ in range(self._settings.max_code_allocation_attempts):
            code = random_code(self._settings.code_length)
            if code.lower() in self._settings.reserved_codes:
                continue
            link = Link(
                code=code,
                target_url=target,
                created_at=utcnow(),
                expires_at=expires_at,
                owner=owner,
                idempotency_key=idempotency_key,
            )
            try:
                return self._repo.insert(link)
            except DuplicateCodeError as exc:
                last_error = exc
                continue
        raise CodeAllocationError(
            "could not allocate a unique short code; increase SHORTENER_CODE_LENGTH",
            details={"attempts": self._settings.max_code_allocation_attempts,
                     "last_error": str(last_error) if last_error else None},
        )

    # -- reads ------------------------------------------------------------

    def get_link(self, code: str) -> Link:
        """Fetch a link regardless of state (used by the metadata endpoint)."""
        link = self._repo.get(code)
        if link is None:
            raise LinkNotFoundError("no link with that code", details={"code": code})
        return link

    def resolve(self, code: str) -> Link:
        """Fetch a link for redirection, enforcing lifecycle state.

        404 means "never existed"; 410 means "existed, now gone". Distinct
        signals matter: crawlers de-index on 410 but keep retrying a 404.
        """
        link = self.get_link(code)
        if link.is_deleted():
            raise LinkGoneError("link has been deleted", details={"code": code})
        if link.is_expired():
            raise LinkGoneError("link has expired", details={"code": code})
        return link

    def delete_link(self, code: str) -> None:
        """Soft delete. Codes are never reused -- reuse would silently
        redirect old traffic to a new destination."""
        existing = self._repo.get(code)
        if existing is None:
            raise LinkNotFoundError("no link with that code", details={"code": code})
        if not self._repo.soft_delete(code, utcnow()):
            raise LinkGoneError("link is already deleted", details={"code": code})

    # -- analytics --------------------------------------------------------

    def record_click(
        self,
        code: str,
        *,
        client_ip: str | None,
        user_agent: str | None,
        referrer: str | None,
    ) -> None:
        event = analytics.build_click_event(
            code=code,
            client_ip=client_ip,
            user_agent=user_agent,
            referrer=referrer,
            salt=self._settings.ip_hash_salt,
        )
        self._repo.record_click(event)

    def stats(self, code: str, *, window_days: int = 30) -> StatsResponse:
        # Deleted links keep their history: deleting a link must not destroy
        # the audit trail of where its traffic went.
        self.get_link(code)
        return analytics.summarize(code, self._repo.clicks_for(code), window_days=window_days)

    # -- ops --------------------------------------------------------------

    def readiness(self) -> dict[str, str]:
        checks: dict[str, str] = {}
        try:
            self._repo.healthcheck()
            checks["storage"] = "ok"
        except Exception as exc:  # pragma: no cover - exercised via fault injection
            checks["storage"] = f"error: {exc}"
        return checks

"""Domain error hierarchy.

Every error carries a stable machine-readable ``code`` so clients can branch on
behaviour without string-matching human messages, and an HTTP status so the API
layer never has to re-derive one.
"""

from __future__ import annotations


class ShortenerError(Exception):
    """Base class for all expected (non-bug) failures."""

    code = "internal_error"
    status_code = 500

    def __init__(self, message: str, *, details: dict | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}

    def to_payload(self) -> dict:
        return {
            "error": {
                "code": self.code,
                "message": self.message,
                "details": self.details,
            }
        }


class ValidationError(ShortenerError):
    code = "validation_error"
    status_code = 422


class UnsafeUrlError(ValidationError):
    """The target URL was rejected by a security guardrail."""

    code = "unsafe_url"
    status_code = 422


class AliasUnavailableError(ShortenerError):
    code = "alias_unavailable"
    status_code = 409


class CodeAllocationError(ShortenerError):
    """Ran out of attempts trying to find a free random short code."""

    code = "code_allocation_failed"
    status_code = 503


class LinkNotFoundError(ShortenerError):
    code = "link_not_found"
    status_code = 404


class LinkGoneError(ShortenerError):
    """The link existed but is expired or deleted -- semantically different
    from never having existed, and clients should not retry."""

    code = "link_gone"
    status_code = 410


class RateLimitedError(ShortenerError):
    code = "rate_limited"
    status_code = 429

    def __init__(self, message: str, *, retry_after: float, details: dict | None = None) -> None:
        super().__init__(message, details=details)
        self.retry_after = retry_after


class IdempotencyConflictError(ShortenerError):
    """Same Idempotency-Key replayed with a different request body."""

    code = "idempotency_conflict"
    status_code = 409

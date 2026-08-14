"""Domain entities and API schemas.

Internal entities are plain dataclasses so the storage layer never depends on
the HTTP framework; the pydantic models exist only at the API boundary.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from pydantic import BaseModel, Field


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def from_iso(value: str | None) -> datetime | None:
    if value is None:
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


# --------------------------------------------------------------------------
# Internal entities
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Link:
    code: str
    target_url: str
    created_at: datetime
    expires_at: datetime | None = None
    deleted_at: datetime | None = None
    owner: str = "anonymous"
    idempotency_key: str | None = None

    def is_expired(self, now: datetime | None = None) -> bool:
        if self.expires_at is None:
            return False
        return (now or utcnow()) >= self.expires_at

    def is_deleted(self) -> bool:
        return self.deleted_at is not None

    def is_active(self, now: datetime | None = None) -> bool:
        return not self.is_deleted() and not self.is_expired(now)


@dataclass(frozen=True)
class ClickEvent:
    code: str
    occurred_at: datetime
    referrer_host: str | None
    user_agent_family: str
    visitor_hash: str


# --------------------------------------------------------------------------
# API schemas
# --------------------------------------------------------------------------


class CreateLinkRequest(BaseModel):
    target_url: str = Field(..., description="Absolute http(s) URL to redirect to.")
    alias: str | None = Field(
        default=None,
        description="Optional custom short code. Must be URL-safe and unused.",
    )
    ttl_seconds: int | None = Field(
        default=None,
        ge=1,
        description="Optional lifetime. The link returns 410 Gone once elapsed.",
    )

    def fingerprint(self) -> str:
        """Stable representation used to detect idempotency-key replays that
        carry a *different* body."""
        return f"{self.target_url}|{self.alias or ''}|{self.ttl_seconds or ''}"


class LinkResponse(BaseModel):
    code: str
    short_url: str
    target_url: str
    created_at: str
    expires_at: str | None = None
    active: bool

    @classmethod
    def from_link(cls, link: Link, base_url: str) -> "LinkResponse":
        return cls(
            code=link.code,
            short_url=f"{base_url.rstrip('/')}/{link.code}",
            target_url=link.target_url,
            created_at=to_iso(link.created_at) or "",
            expires_at=to_iso(link.expires_at),
            active=link.is_active(),
        )


class TimeSeriesPoint(BaseModel):
    date: str
    clicks: int


class LabelCount(BaseModel):
    label: str
    clicks: int


class StatsResponse(BaseModel):
    code: str
    total_clicks: int
    unique_visitors: int
    first_click_at: str | None
    last_click_at: str | None
    clicks_by_day: list[TimeSeriesPoint]
    top_referrers: list[LabelCount]
    top_user_agents: list[LabelCount]


class HealthResponse(BaseModel):
    status: str
    service: str
    version: str


class ReadinessResponse(BaseModel):
    status: str
    checks: dict[str, str]

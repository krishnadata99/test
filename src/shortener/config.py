"""Runtime configuration for the URL shortener service.

Configuration is read from the environment once at process start and passed
explicitly into the app factory. No module-level singletons are read at import
time, which keeps the service trivially testable (tests build their own
``Settings`` instead of mutating global state).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:  # pragma: no cover - defensive
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_csv(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return tuple(item.strip().lower() for item in raw.split(",") if item.strip())


@dataclass(frozen=True)
class Settings:
    """Immutable service configuration."""

    # Identity / addressing
    base_url: str = "http://localhost:8000"
    service_name: str = "url-shortener"

    # Storage
    database_url: str = "sqlite:///./data/shortener.db"

    # Short-code generation
    code_length: int = 7
    max_code_allocation_attempts: int = 5
    min_alias_length: int = 3
    max_alias_length: int = 32

    # Limits
    max_url_length: int = 2048
    default_ttl_seconds: int | None = None
    max_ttl_seconds: int = 60 * 60 * 24 * 365 * 5

    # Rate limiting (token bucket, per client identity)
    rate_limit_enabled: bool = True
    rate_limit_capacity: int = 60
    rate_limit_refill_per_second: float = 1.0

    # Security guardrails
    allowed_schemes: tuple[str, ...] = ("http", "https")
    block_private_networks: bool = True
    blocked_hosts: tuple[str, ...] = ()
    reserved_codes: frozenset[str] = field(
        default_factory=lambda: frozenset(
            {
                "api",
                "healthz",
                "readyz",
                "metrics",
                "docs",
                "redoc",
                "openapi.json",
                "static",
                "admin",
                "login",
            }
        )
    )

    # Privacy: click IPs are never stored raw, only salted-hashed.
    ip_hash_salt: str = "dev-salt-change-me"

    # Observability
    log_level: str = "INFO"

    @property
    def sqlite_path(self) -> str:
        if not self.database_url.startswith("sqlite:///"):
            raise ValueError(
                f"Only sqlite:/// URLs are supported by this prototype, got {self.database_url!r}"
            )
        return self.database_url[len("sqlite:///") :]

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            base_url=os.environ.get("SHORTENER_BASE_URL", "http://localhost:8000").rstrip("/"),
            database_url=os.environ.get("SHORTENER_DATABASE_URL", "sqlite:///./data/shortener.db"),
            code_length=_env_int("SHORTENER_CODE_LENGTH", 7),
            max_url_length=_env_int("SHORTENER_MAX_URL_LENGTH", 2048),
            rate_limit_enabled=_env_bool("SHORTENER_RATE_LIMIT_ENABLED", True),
            rate_limit_capacity=_env_int("SHORTENER_RATE_LIMIT_CAPACITY", 60),
            rate_limit_refill_per_second=float(
                os.environ.get("SHORTENER_RATE_LIMIT_REFILL", "1.0")
            ),
            block_private_networks=_env_bool("SHORTENER_BLOCK_PRIVATE_NETWORKS", True),
            blocked_hosts=_env_csv("SHORTENER_BLOCKED_HOSTS", ()),
            ip_hash_salt=os.environ.get("SHORTENER_IP_HASH_SALT", "dev-salt-change-me"),
            log_level=os.environ.get("SHORTENER_LOG_LEVEL", "INFO"),
        )

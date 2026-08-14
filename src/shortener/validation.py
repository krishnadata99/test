"""Target-URL safety validation.

A URL shortener is an open redirector by construction, which makes it an
attractive component for phishing, SSRF pivots and protocol smuggling. This
module is the single choke point where a candidate target is accepted or
rejected, so the guardrails can be reviewed and tested in one place.

Checks applied, in order:

1. Length bound (cheap, rejects payload stuffing first).
2. Parseability.
3. Scheme allowlist -- blocks ``javascript:``, ``data:``, ``file:``, etc.
4. Host presence and normalisation (IDNA, lowercase, trailing-dot strip).
5. Credential rejection -- ``https://user:pass@host`` is a classic
   display-spoofing vector.
6. Private / loopback / link-local / reserved address blocking (SSRF).
7. Operator blocklist.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

from .errors import UnsafeUrlError, ValidationError

_BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal")


@dataclass(frozen=True)
class UrlPolicy:
    """The subset of settings this module needs, decoupled from ``Settings``."""

    allowed_schemes: tuple[str, ...] = ("http", "https")
    max_url_length: int = 2048
    block_private_networks: bool = True
    blocked_hosts: tuple[str, ...] = ()


def _host_is_private(host: str) -> bool:
    """True if ``host`` is a literal IP inside a non-public range.

    Hostnames are *not* resolved here: DNS resolution at validation time is
    both slow and racy (a name can re-resolve to 127.0.0.1 after the check).
    Egress-side protection is the correct layer for that and is documented as
    a known limitation.
    """
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    )


def normalize_and_validate(raw_url: str, policy: UrlPolicy) -> str:
    """Return a normalised, safe URL or raise.

    Raises:
        ValidationError: the input is not a usable URL.
        UnsafeUrlError: the URL parses but violates a security guardrail.
    """
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise ValidationError("target_url must be a non-empty string")

    candidate = raw_url.strip()
    if len(candidate) > policy.max_url_length:
        raise ValidationError(
            f"target_url exceeds the maximum length of {policy.max_url_length} characters",
            details={"length": len(candidate)},
        )

    try:
        parts = urlsplit(candidate)
    except ValueError as exc:
        raise ValidationError(f"target_url is not parseable: {exc}") from exc

    scheme = parts.scheme.lower()
    if scheme not in policy.allowed_schemes:
        raise UnsafeUrlError(
            f"scheme {scheme or '(missing)'!r} is not allowed",
            details={"allowed_schemes": list(policy.allowed_schemes)},
        )

    if parts.username or parts.password:
        raise UnsafeUrlError("embedded credentials are not allowed in target_url")

    host = (parts.hostname or "").strip().rstrip(".")
    if not host:
        raise ValidationError("target_url must include a host")

    try:
        host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        # Not IDNA-encodable (e.g. an IPv6 literal or an over-long label).
        host = host.lower()

    if policy.block_private_networks:
        if host in {"localhost"} or host.endswith(_BLOCKED_HOST_SUFFIXES):
            raise UnsafeUrlError("target_url points at a non-public host")
        if _host_is_private(host):
            raise UnsafeUrlError("target_url points at a private or reserved IP address")

    if host in {blocked.lower() for blocked in policy.blocked_hosts}:
        raise UnsafeUrlError("target_url host is blocked by operator policy")

    # An IPv6 literal must keep its brackets when re-assembled into a netloc.
    netloc = f"[{host}]" if ":" in host else host
    if parts.port is not None:
        netloc = f"{netloc}:{parts.port}"

    normalized = urlunsplit((scheme, netloc, parts.path or "/", parts.query, parts.fragment))
    return normalized

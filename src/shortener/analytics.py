"""Click analytics: capture and aggregation.

Privacy is a design constraint, not an afterthought. Raw IP addresses and raw
User-Agent strings are never persisted:

* the visitor identity is a salted SHA-256 truncated to 128 bits, which
  supports "unique visitors" counting without storing a personal identifier;
* the User-Agent is bucketed into a coarse family before storage;
* the referrer is reduced to its host, dropping query strings that routinely
  leak session tokens.
"""

from __future__ import annotations

import hashlib
from urllib.parse import urlsplit

from .models import ClickEvent, StatsResponse, TimeSeriesPoint, LabelCount, to_iso, utcnow
from .storage import aggregate_by_day, top_labels

_UA_FAMILIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    # Order matters: bots first, then the specific engines that also claim
    # to be older/other browsers in their UA string.
    ("bot", ("bot", "crawler", "spider", "slurp", "curl", "wget", "python-requests", "httpx")),
    ("edge", ("edg/",)),
    ("opera", ("opr/", "opera")),
    ("chrome", ("chrome", "crios")),
    ("firefox", ("firefox", "fxios")),
    ("safari", ("safari",)),
)


def user_agent_family(user_agent: str | None) -> str:
    """Bucket a raw User-Agent into a coarse, non-identifying family."""
    if not user_agent:
        return "unknown"
    lowered = user_agent.lower()
    for family, needles in _UA_FAMILIES:
        if any(needle in lowered for needle in needles):
            return family
    return "other"


def referrer_host(referrer: str | None) -> str | None:
    """Reduce a Referer header to its bare host, or None if absent/opaque."""
    if not referrer:
        return None
    try:
        host = urlsplit(referrer).hostname
    except ValueError:
        return None
    return host.lower() if host else None


def visitor_hash(client_ip: str | None, user_agent: str | None, salt: str) -> str:
    """Pseudonymous, non-reversible visitor identity.

    Includes the UA family (not the raw UA) so that two devices behind one NAT
    are more likely to separate, while keeping the output stable for a repeat
    visitor within the same salt epoch. Rotating ``salt`` erases the linkage --
    the intended mechanism for a retention policy.
    """
    material = f"{salt}|{client_ip or 'unknown'}|{user_agent_family(user_agent)}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def build_click_event(
    *,
    code: str,
    client_ip: str | None,
    user_agent: str | None,
    referrer: str | None,
    salt: str,
) -> ClickEvent:
    return ClickEvent(
        code=code,
        occurred_at=utcnow(),
        referrer_host=referrer_host(referrer),
        user_agent_family=user_agent_family(user_agent),
        visitor_hash=visitor_hash(client_ip, user_agent, salt),
    )


def summarize(code: str, events: list[ClickEvent], *, window_days: int = 30) -> StatsResponse:
    """Aggregate raw click events into the public stats shape."""
    ordered = sorted(events, key=lambda event: event.occurred_at)
    return StatsResponse(
        code=code,
        total_clicks=len(ordered),
        unique_visitors=len({event.visitor_hash for event in ordered}),
        first_click_at=to_iso(ordered[0].occurred_at) if ordered else None,
        last_click_at=to_iso(ordered[-1].occurred_at) if ordered else None,
        clicks_by_day=[
            TimeSeriesPoint(date=day, clicks=count)
            for day, count in aggregate_by_day(ordered, days=window_days)
        ],
        top_referrers=[
            LabelCount(label=label, clicks=count)
            for label, count in top_labels([event.referrer_host for event in ordered])
        ],
        top_user_agents=[
            LabelCount(label=label, clicks=count)
            for label, count in top_labels(
                [event.user_agent_family for event in ordered], fallback="unknown"
            )
        ],
    )

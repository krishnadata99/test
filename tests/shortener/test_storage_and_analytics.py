"""Storage, codec, analytics and rate-limiter unit tests."""

from __future__ import annotations

import os
import tempfile
import threading
from datetime import timedelta

import pytest

from shortener import analytics
from shortener.codec import decode_base62, encode_base62, is_valid_alias, random_code
from shortener.models import ClickEvent, Link, utcnow
from shortener.ratelimit import TokenBucketRateLimiter
from shortener.storage import (
    DuplicateCodeError,
    InMemoryLinkRepository,
    SqliteLinkRepository,
    aggregate_by_day,
    top_labels,
)


# -- codec -----------------------------------------------------------------


@pytest.mark.parametrize("number", [0, 1, 61, 62, 3843, 999_999_999])
def test_base62_round_trip(number):
    assert decode_base62(encode_base62(number)) == number


def test_base62_rejects_negative():
    with pytest.raises(ValueError):
        encode_base62(-1)


def test_base62_rejects_foreign_characters():
    with pytest.raises(ValueError):
        decode_base62("abc!")


def test_random_codes_are_the_requested_length():
    assert all(len(random_code(7)) == 7 for _ in range(20))


@pytest.mark.parametrize(
    "alias,valid",
    [("abc", True), ("a-b_C9", True), ("ab", False), ("x" * 33, False), ("a b", False)],
)
def test_alias_validation(alias, valid):
    assert is_valid_alias(alias, min_length=3, max_length=32) is valid


# -- repositories ----------------------------------------------------------


@pytest.fixture(params=["memory", "sqlite"])
def repo(request):
    if request.param == "memory":
        yield InMemoryLinkRepository()
        return
    with tempfile.TemporaryDirectory() as directory:
        yield SqliteLinkRepository(os.path.join(directory, "test.db"))


def make_link(code="abc1234", **kwargs) -> Link:
    return Link(code=code, target_url="https://example.com/x", created_at=utcnow(), **kwargs)


def test_insert_and_get(repo):
    repo.insert(make_link())
    assert repo.get("abc1234").target_url == "https://example.com/x"


def test_get_missing_returns_none(repo):
    assert repo.get("nope") is None


def test_duplicate_code_raises(repo):
    repo.insert(make_link())
    with pytest.raises(DuplicateCodeError):
        repo.insert(make_link())


def test_idempotency_lookup(repo):
    repo.insert(make_link(idempotency_key="key-1"))
    assert repo.find_by_idempotency_key("key-1").code == "abc1234"
    assert repo.find_by_idempotency_key("key-2") is None


def test_soft_delete_is_idempotent_at_the_repo_layer(repo):
    repo.insert(make_link())
    assert repo.soft_delete("abc1234", utcnow()) is True
    assert repo.soft_delete("abc1234", utcnow()) is False
    assert repo.get("abc1234").is_deleted()


def test_clicks_round_trip(repo):
    repo.insert(make_link())
    repo.record_click(
        ClickEvent(code="abc1234", occurred_at=utcnow(), referrer_host="news.example",
                   user_agent_family="chrome", visitor_hash="v1")
    )
    events = repo.clicks_for("abc1234")
    assert len(events) == 1 and events[0].referrer_host == "news.example"


def test_sqlite_survives_reopening():
    """Durability is the whole reason SQLite is the default."""
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "persist.db")
        SqliteLinkRepository(path).insert(make_link())
        assert SqliteLinkRepository(path).get("abc1234") is not None


def test_in_memory_repository_is_thread_safe():
    repo = InMemoryLinkRepository()
    errors: list[Exception] = []

    def insert(index: int) -> None:
        try:
            repo.insert(make_link(code=f"code{index:04d}"))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=insert, args=(i,)) for i in range(50)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors
    assert repo.count_links() == 50


# -- aggregation -----------------------------------------------------------


def test_aggregate_by_day_is_dense():
    now = utcnow()
    events = [
        ClickEvent(code="c", occurred_at=now, referrer_host=None,
                   user_agent_family="chrome", visitor_hash="v")
        for _ in range(3)
    ]
    series = aggregate_by_day(events, days=5)
    assert len(series) == 5
    assert series[-1][1] == 3
    assert sum(count for _, count in series[:-1]) == 0


def test_aggregate_by_day_drops_events_outside_the_window():
    old = utcnow() - timedelta(days=90)
    events = [ClickEvent(code="c", occurred_at=old, referrer_host=None,
                         user_agent_family="chrome", visitor_hash="v")]
    assert sum(count for _, count in aggregate_by_day(events, days=7)) == 0


def test_top_labels_uses_the_fallback_for_missing_values():
    assert top_labels([None, None, "a"]) == [("direct", 2), ("a", 1)]


# -- analytics privacy -----------------------------------------------------


def test_visitor_hash_is_stable_and_non_reversible():
    first = analytics.visitor_hash("1.2.3.4", "curl/8", "salt")
    second = analytics.visitor_hash("1.2.3.4", "curl/8", "salt")
    assert first == second
    assert "1.2.3.4" not in first


def test_rotating_the_salt_breaks_linkage():
    """This is the mechanism behind the retention policy, so it is tested."""
    assert (analytics.visitor_hash("1.2.3.4", "curl/8", "salt-a")
            != analytics.visitor_hash("1.2.3.4", "curl/8", "salt-b"))


@pytest.mark.parametrize(
    "user_agent,family",
    [
        ("Mozilla/5.0 ... Chrome/120 Safari/537", "chrome"),
        ("Mozilla/5.0 ... Firefox/121", "firefox"),
        ("Mozilla/5.0 ... Version/17 Safari/605", "safari"),
        ("Mozilla/5.0 ... Edg/120", "edge"),
        ("Googlebot/2.1", "bot"),
        ("curl/8.4.0", "bot"),
        (None, "unknown"),
        ("SomeUnknownClient/1", "other"),
    ],
)
def test_user_agent_families(user_agent, family):
    assert analytics.user_agent_family(user_agent) == family


def test_referrer_is_reduced_to_a_host():
    assert analytics.referrer_host("https://news.example/a?token=secret") == "news.example"
    assert analytics.referrer_host(None) is None


def test_summarize_counts_unique_visitors():
    now = utcnow()
    events = [
        ClickEvent("c", now, "news.example", "chrome", "v1"),
        ClickEvent("c", now, "news.example", "chrome", "v1"),
        ClickEvent("c", now, None, "firefox", "v2"),
    ]
    summary = analytics.summarize("c", events)
    assert summary.total_clicks == 3
    assert summary.unique_visitors == 2
    assert summary.top_referrers[0].label == "news.example"


# -- rate limiter ----------------------------------------------------------


def test_token_bucket_allows_then_throttles():
    clock = [0.0]
    limiter = TokenBucketRateLimiter(capacity=3, refill_per_second=1.0,
                                     clock=lambda: clock[0])
    assert [limiter.check("ip")[0] for _ in range(4)] == [True, True, True, False]


def test_token_bucket_refills_over_time():
    clock = [0.0]
    limiter = TokenBucketRateLimiter(capacity=2, refill_per_second=1.0,
                                     clock=lambda: clock[0])
    limiter.check("ip")
    limiter.check("ip")
    assert limiter.check("ip")[0] is False
    clock[0] = 2.0
    assert limiter.check("ip")[0] is True


def test_token_bucket_reports_retry_after():
    clock = [0.0]
    limiter = TokenBucketRateLimiter(capacity=1, refill_per_second=0.5,
                                     clock=lambda: clock[0])
    limiter.check("ip")
    allowed, retry_after = limiter.check("ip")
    assert allowed is False
    assert retry_after == pytest.approx(2.0)


def test_buckets_are_per_identity():
    limiter = TokenBucketRateLimiter(capacity=1, refill_per_second=1.0)
    assert limiter.check("a")[0] is True
    assert limiter.check("b")[0] is True


def test_identity_map_is_bounded():
    """An unbounded identity map would itself be a memory-exhaustion vector."""
    limiter = TokenBucketRateLimiter(capacity=1, refill_per_second=1.0,
                                     max_tracked_identities=50)
    for index in range(200):
        limiter.check(f"ip-{index}")
    assert len(limiter._buckets) <= 50


@pytest.mark.parametrize("capacity,refill", [(0, 1.0), (1, 0.0), (1, -1.0)])
def test_rejects_nonsensical_configuration(capacity, refill):
    with pytest.raises(ValueError):
        TokenBucketRateLimiter(capacity=capacity, refill_per_second=refill)

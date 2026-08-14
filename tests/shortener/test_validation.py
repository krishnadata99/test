"""URL guardrail tests.

These are the highest-value unit tests in the product: `validation` is the only
thing standing between the service and being a general-purpose SSRF proxy.
"""

from __future__ import annotations

import pytest

from shortener.errors import UnsafeUrlError, ValidationError
from shortener.validation import UrlPolicy, normalize_and_validate

POLICY = UrlPolicy(blocked_hosts=("phishing.example",))


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("https://example.com", "https://example.com/"),
        ("https://EXAMPLE.com/Path", "https://example.com/Path"),
        ("http://example.com./x", "http://example.com/x"),
        ("  https://example.com/a?b=c#d  ", "https://example.com/a?b=c#d"),
        ("https://example.com:8443/x", "https://example.com:8443/x"),
    ],
)
def test_normalises_valid_urls(raw, expected):
    assert normalize_and_validate(raw, POLICY) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "file:///etc/passwd",
        "ftp://example.com/x",
        "gopher://example.com",
    ],
)
def test_rejects_disallowed_schemes(raw):
    with pytest.raises(UnsafeUrlError):
        normalize_and_validate(raw, POLICY)


@pytest.mark.parametrize(
    "raw",
    [
        "http://127.0.0.1/admin",
        "http://localhost/admin",
        "http://10.0.0.1/x",
        "http://192.168.1.1/x",
        "http://172.16.0.1/x",
        "http://169.254.169.254/latest/meta-data/",   # cloud metadata endpoint
        "http://0.0.0.0/x",
        "http://[::1]/x",
        "http://service.internal/x",
        "http://box.local/x",
    ],
)
def test_blocks_private_and_reserved_targets(raw):
    with pytest.raises(UnsafeUrlError):
        normalize_and_validate(raw, POLICY)


def test_private_targets_allowed_when_policy_disabled():
    policy = UrlPolicy(block_private_networks=False)
    assert normalize_and_validate("http://127.0.0.1/x", policy) == "http://127.0.0.1/x"


def test_rejects_embedded_credentials():
    with pytest.raises(UnsafeUrlError, match="credentials"):
        normalize_and_validate("https://user:pass@example.com/", POLICY)


def test_rejects_operator_blocklist():
    with pytest.raises(UnsafeUrlError, match="blocked by operator"):
        normalize_and_validate("https://phishing.example/login", POLICY)


def test_rejects_missing_host():
    with pytest.raises(ValidationError):
        normalize_and_validate("https:///nohost", POLICY)


def test_rejects_empty_input():
    with pytest.raises(ValidationError):
        normalize_and_validate("   ", POLICY)


def test_enforces_length_limit():
    policy = UrlPolicy(max_url_length=40)
    with pytest.raises(ValidationError, match="maximum length"):
        normalize_and_validate("https://example.com/" + "x" * 100, policy)


def test_idna_hosts_are_punycoded():
    # A unicode host must normalise to its ASCII form, or two spellings of the
    # same host would be treated as different targets.
    assert normalize_and_validate("https://münchen.example/x", POLICY).startswith(
        "https://xn--mnchen-3ya.example/"
    )

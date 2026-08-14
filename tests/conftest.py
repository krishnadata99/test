from __future__ import annotations

import os
import sys

import pytest

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from fastapi.testclient import TestClient  # noqa: E402

from shortener.app import create_app  # noqa: E402
from shortener.config import Settings  # noqa: E402
from shortener.service import ShortenerService  # noqa: E402
from shortener.storage import InMemoryLinkRepository  # noqa: E402


@pytest.fixture
def settings() -> Settings:
    """Rate limiting off by default so unrelated tests are not throttled."""
    return Settings(
        database_url="memory://",
        base_url="http://test.local",
        rate_limit_enabled=False,
        ip_hash_salt="test-salt",
    )


@pytest.fixture
def repository() -> InMemoryLinkRepository:
    return InMemoryLinkRepository()


@pytest.fixture
def service(repository, settings) -> ShortenerService:
    return ShortenerService(repository, settings)


@pytest.fixture
def client(settings, repository) -> TestClient:
    return TestClient(create_app(settings, repository), follow_redirects=False)

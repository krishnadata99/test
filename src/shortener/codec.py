"""Short-code generation and encoding.

Two strategies are supported and both are intentionally exposed:

``base62`` sequential encoding
    Deterministic, dense, and useful for tests and for migrating an existing
    integer keyspace. Enumerable by design -- never use for private links.

``random`` codes
    Drawn from ``secrets`` so codes are not guessable. This is the default for
    the service; collisions are handled by the repository with a bounded retry
    loop rather than by a pre-flight existence check (which would race).
"""

from __future__ import annotations

import re
import secrets
import string

ALPHABET = string.digits + string.ascii_uppercase + string.ascii_lowercase
_BASE = len(ALPHABET)
_INDEX = {char: position for position, char in enumerate(ALPHABET)}

ALIAS_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")


def encode_base62(number: int) -> str:
    """Encode a non-negative integer as a base62 string."""
    if number < 0:
        raise ValueError("base62 encoding is defined for non-negative integers only")
    if number == 0:
        return ALPHABET[0]
    digits: list[str] = []
    while number:
        number, remainder = divmod(number, _BASE)
        digits.append(ALPHABET[remainder])
    return "".join(reversed(digits))


def decode_base62(token: str) -> int:
    """Inverse of :func:`encode_base62`."""
    if not token:
        raise ValueError("cannot decode an empty token")
    total = 0
    for char in token:
        try:
            total = total * _BASE + _INDEX[char]
        except KeyError as exc:
            raise ValueError(f"character {char!r} is not in the base62 alphabet") from exc
    return total


def random_code(length: int) -> str:
    """Return an unguessable short code of ``length`` characters."""
    if length < 1:
        raise ValueError("code length must be at least 1")
    return "".join(secrets.choice(ALPHABET) for _ in range(length))


def is_valid_alias(alias: str, *, min_length: int, max_length: int) -> bool:
    """Custom aliases are restricted to a URL-safe charset and a length band."""
    if not (min_length <= len(alias) <= max_length):
        return False
    return bool(ALIAS_PATTERN.match(alias))

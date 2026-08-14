"""The model seam.

Agents in this prototype are deterministic so that gate behaviour is
reproducible and the orchestration layer -- the thing being evaluated -- is not
confounded by model variance. This module is the single place a real model
plugs in.

``DeterministicProvider`` is the default and needs no credentials.
``AnthropicProvider`` is a thin adapter that is only constructed when an API key
is present; it is never imported at module load, so the package has no hard
dependency on the SDK.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from typing import Protocol


@dataclass
class Completion:
    text: str
    provider: str
    model: str
    tokens_in: int = 0
    tokens_out: int = 0
    cached: bool = False


class LLMProvider(Protocol):
    name: str

    def complete(self, prompt: str, *, system: str = "", max_tokens: int = 2048) -> Completion: ...


class DeterministicProvider:
    """Returns a stable, prompt-derived stub.

    Useful for two things: keeping runs reproducible, and proving that the
    engine never depends on model output for control flow -- swap this in and
    every gate still behaves identically.
    """

    name = "deterministic"

    def __init__(self, model: str = "deterministic-v1") -> None:
        self.model = model

    def complete(self, prompt: str, *, system: str = "", max_tokens: int = 2048) -> Completion:
        digest = hashlib.sha256((system + prompt).encode("utf-8")).hexdigest()[:12]
        return Completion(
            text=f"[deterministic:{digest}] {prompt.strip()[:200]}",
            provider=self.name,
            model=self.model,
            tokens_in=len(prompt.split()),
            tokens_out=0,
        )


class AnthropicProvider:
    """Adapter for the Anthropic Messages API.

    Constructed lazily and only when ``ANTHROPIC_API_KEY`` is set. Kept
    deliberately minimal: retries and rate limiting belong to the engine's
    retry policy, not to a second, competing retry loop here.
    """

    name = "anthropic"

    def __init__(self, model: str = "claude-sonnet-5", api_key: str | None = None) -> None:
        key = api_key or os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise RuntimeError("ANTHROPIC_API_KEY is not set")
        try:
            import anthropic  # noqa: PLC0415 - intentionally lazy
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError(
                "the 'anthropic' package is not installed; run `pip install anthropic`"
            ) from exc
        self.model = model
        self._client = anthropic.Anthropic(api_key=key)

    def complete(self, prompt: str, *, system: str = "", max_tokens: int = 2048) -> Completion:
        message = self._client.messages.create(
            model=self.model,
            max_tokens=max_tokens,
            system=system or "You are a senior software engineer.",
            messages=[{"role": "user", "content": prompt}],
        )
        text = "".join(block.text for block in message.content if block.type == "text")
        return Completion(
            text=text,
            provider=self.name,
            model=self.model,
            tokens_in=message.usage.input_tokens,
            tokens_out=message.usage.output_tokens,
        )


def build_provider(kind: str = "auto", model: str | None = None) -> LLMProvider:
    if kind == "deterministic":
        return DeterministicProvider()
    if kind == "anthropic":
        return AnthropicProvider(model=model or "claude-sonnet-5")
    if kind == "auto":
        if os.environ.get("ANTHROPIC_API_KEY"):
            try:
                return AnthropicProvider(model=model or "claude-sonnet-5")
            except RuntimeError:
                pass
        return DeterministicProvider()
    raise ValueError(f"unknown provider {kind!r}")

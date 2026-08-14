"""Agent contract and registry.

An agent is a deterministic, tool-using worker: given a context, it inspects
the real repository, runs real tooling, and returns artifacts, decisions and
facts. It does *not* decide whether it may run, whether its output is
acceptable, or what happens next -- those belong to policy, gates, and the
engine respectively.

Determinism is a deliberate choice for this prototype: the orchestration layer
is the object under evaluation, and a non-deterministic generator would make
gate behaviour unreproducible. :mod:`orchestrator.llm` defines the seam where a
model-backed agent plugs in without touching the engine.
"""

from __future__ import annotations

import os
import subprocess
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from ..types import Artifact, Decision, TaskResult, TaskSpec


@dataclass
class AgentContext:
    """Everything an agent is allowed to see."""

    run_id: str
    spec: TaskSpec
    blackboard: dict[str, Any]
    artifacts: dict[str, Artifact]
    workspace: str          # repository root
    output_dir: str         # run-scoped directory for generated files
    attempt: int = 1
    llm: Any = None         # orchestrator.llm.LLMProvider
    notes: list[str] = field(default_factory=list)

    def artifact(self, name: str) -> Artifact | None:
        return self.artifacts.get(name)

    def fact(self, key: str, default: Any = None) -> Any:
        return self.blackboard.get(key, default)

    def param(self, key: str, default: Any = None) -> Any:
        return self.spec.params.get(key, default)

    def decision(
        self,
        summary: str,
        rationale: str,
        *,
        alternatives: list[str] | None = None,
        derived_from: list[str] | None = None,
        confidence: float = 1.0,
    ) -> Decision:
        return Decision(
            id=f"dec-{uuid.uuid4().hex[:8]}",
            node_id=self.spec.id,
            summary=summary,
            rationale=rationale,
            alternatives=alternatives or [],
            derived_from=derived_from or [],
            confidence=confidence,
        )

    def run_command(
        self,
        command: list[str],
        *,
        timeout: int = 300,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess:
        """Run a tool in the workspace.

        Agents shell out for real (pytest, python -c ...). Timeouts are
        mandatory: a hung subprocess would defeat the engine's own timeout and
        deadlock the run.

        ``ORCHESTRATOR_CHILD_RUN`` is always set in the child environment. The
        orchestrator's own end-to-end tests read it and skip, which is what
        stops "an agent runs pytest, which runs a test that starts an agent"
        from recursing without bound. Never run with ``shell=True``: the
        command is a list precisely so nothing is re-parsed by a shell.
        """
        child_env = dict(os.environ)
        child_env["ORCHESTRATOR_CHILD_RUN"] = "1"
        if env:
            child_env.update(env)
        return subprocess.run(
            command,
            cwd=cwd or self.workspace,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=child_env,
        )


class Agent(Protocol):
    name: str

    def run(self, context: AgentContext) -> TaskResult: ...


_REGISTRY: dict[str, Callable[[], Agent]] = {}


def register(name: str) -> Callable[[type], type]:
    def decorator(cls: type) -> type:
        if name in _REGISTRY:
            raise ValueError(f"agent {name!r} is already registered")
        cls.name = name  # type: ignore[attr-defined]
        _REGISTRY[name] = cls  # type: ignore[assignment]
        return cls

    return decorator


def build_agent(name: str) -> Agent:
    try:
        factory = _REGISTRY[name]
    except KeyError as exc:
        raise KeyError(f"unknown agent {name!r}; registered: {sorted(_REGISTRY)}") from exc
    return factory()


def registered_agents() -> list[str]:
    return sorted(_REGISTRY)


class BaseAgent:
    """Shared helpers. Subclasses implement :meth:`execute`."""

    name = "base"

    def run(self, context: AgentContext) -> TaskResult:
        try:
            return self.execute(context)
        except Exception as exc:  # noqa: BLE001 - agent faults must not kill the run
            return TaskResult.failure(
                summary=f"{self.name} raised {type(exc).__name__}",
                error=f"{type(exc).__name__}: {exc}",
            )

    def execute(self, context: AgentContext) -> TaskResult:  # pragma: no cover - abstract
        raise NotImplementedError

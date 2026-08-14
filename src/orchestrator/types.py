"""Core value types shared across the orchestration layer.

Everything here is serialisable to plain JSON. That is a hard requirement: a
run must be checkpointable to disk mid-flight and resumable in a *different*
process, which is what makes safe-stop and human approval gates workable rather
than decorative.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, asdict
from enum import Enum
from typing import Any, Callable


class NodeStatus(str, Enum):
    PENDING = "pending"          # not yet eligible
    READY = "ready"              # dependencies satisfied, entry gate not yet run
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"            # exhausted retries and had no fallback
    SKIPPED = "skipped"          # entry gate said "not applicable"
    BLOCKED = "blocked"          # upstream failed, or policy denied
    AWAITING_APPROVAL = "awaiting_approval"
    ROLLED_BACK = "rolled_back"
    INVALIDATED = "invalidated"  # re-planner voided a previously good result


TERMINAL_STATUSES = {
    NodeStatus.SUCCEEDED,
    NodeStatus.FAILED,
    NodeStatus.SKIPPED,
    NodeStatus.BLOCKED,
    NodeStatus.ROLLED_BACK,
}


class RunStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    HALTED_FOR_APPROVAL = "halted_for_approval"
    SAFE_STOPPED = "safe_stopped"


class Impact(str, Enum):
    """How consequential a node's action is. Drives approval policy."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class Autonomy(str, Enum):
    """Operator-selected autonomy boundary for a whole run.

    The orchestrator never widens its own autonomy; this value is set by the
    human at launch and is the ceiling for every node.
    """

    MANUAL = "manual"          # approve every node
    SUPERVISED = "supervised"  # approve HIGH and CRITICAL impact nodes
    AUTONOMOUS = "autonomous"  # approve CRITICAL only
    UNATTENDED = "unattended"  # never prompt; CRITICAL nodes are blocked instead


@dataclass
class Artifact:
    """A concrete output produced by an agent.

    ``fingerprint`` is what the re-planner diffs. Two runs that produce
    byte-identical content produce the same fingerprint, so downstream work can
    be legitimately reused instead of re-run.
    """

    name: str
    kind: str                    # "document" | "code" | "schema" | "report" | "decision"
    path: str | None = None
    content: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def fingerprint(self) -> str:
        material = json.dumps(
            {"name": self.name, "kind": self.kind, "content": self.content,
             "metadata": _stable(self.metadata)},
            sort_keys=True,
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]

    def to_dict(self) -> dict:
        data = asdict(self)
        data["fingerprint"] = self.fingerprint
        return data


@dataclass
class Decision:
    """One node of the decision lineage graph.

    ``derived_from`` links a decision to the artifacts and prior decisions that
    justified it, which is what makes the audit trail a graph rather than a
    flat log. "Why is the code like this?" is answerable by walking backwards.
    """

    id: str
    node_id: str
    summary: str
    rationale: str
    alternatives: list[str] = field(default_factory=list)
    derived_from: list[str] = field(default_factory=list)
    confidence: float = 1.0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class TaskResult:
    """What an agent hands back."""

    ok: bool
    summary: str
    artifacts: list[Artifact] = field(default_factory=list)
    decisions: list[Decision] = field(default_factory=list)
    facts: dict[str, Any] = field(default_factory=dict)   # merged into the blackboard
    metrics: dict[str, float] = field(default_factory=dict)
    error: str | None = None
    # A node can ask the planner to graft extra work in (dynamic re-planning).
    requested_nodes: list["TaskSpec"] = field(default_factory=list)
    # A node can request a hard stop that no retry policy will override.
    safe_stop_reason: str | None = None

    @classmethod
    def failure(cls, summary: str, error: str) -> "TaskResult":
        return cls(ok=False, summary=summary, error=error)


GateFn = Callable[["GateContext"], "GateVerdict"]


@dataclass
class GateVerdict:
    passed: bool
    reason: str
    # "skip" turns a failed *entry* gate into a legitimate no-op rather than a
    # failure -- the difference between "not applicable" and "broken".
    skip: bool = False

    @classmethod
    def ok(cls, reason: str = "satisfied") -> "GateVerdict":
        return cls(passed=True, reason=reason)

    @classmethod
    def block(cls, reason: str) -> "GateVerdict":
        return cls(passed=False, reason=reason)

    @classmethod
    def not_applicable(cls, reason: str) -> "GateVerdict":
        return cls(passed=False, reason=reason, skip=True)


@dataclass
class GateContext:
    node_id: str
    blackboard: dict[str, Any]
    artifacts: dict[str, Artifact]
    result: TaskResult | None = None


@dataclass
class RetryPolicy:
    max_attempts: int = 1
    backoff_seconds: float = 0.0
    backoff_multiplier: float = 2.0
    # Errors that are pointless to retry (a validation failure will fail the
    # same way forever). Matched as a substring of the error text.
    non_retryable_markers: tuple[str, ...] = ("validation", "policy_denied", "unsupported")

    def is_retryable(self, error: str | None) -> bool:
        if not error:
            return True
        lowered = error.lower()
        return not any(marker in lowered for marker in self.non_retryable_markers)

    def delay_for(self, attempt: int) -> float:
        return self.backoff_seconds * (self.backoff_multiplier ** max(0, attempt - 1))


@dataclass
class TaskSpec:
    """A unit of work in the SDLC graph."""

    id: str
    stage: str                       # requirements | design | implementation | ...
    description: str
    agent: str                       # registry key
    depends_on: list[str] = field(default_factory=list)
    impact: Impact = Impact.LOW
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    # Named gates, resolved against the gate registry at build time.
    entry_gates: list[str] = field(default_factory=list)
    exit_gates: list[str] = field(default_factory=list)
    # Agent to run instead if the primary exhausts its retries.
    fallback_agent: str | None = None
    # Agent that undoes this node's side effects during rollback.
    compensation_agent: str | None = None
    # Free-form input handed to the agent.
    params: dict[str, Any] = field(default_factory=dict)
    # Tags consumed by the policy engine (e.g. "writes_repo", "public_api").
    tags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["impact"] = self.impact.value
        return data


def _stable(value: Any) -> Any:
    """Coerce a value into something json.dumps can order deterministically."""
    if isinstance(value, dict):
        return {key: _stable(value[key]) for key in sorted(value)}
    if isinstance(value, (list, tuple)):
        return [_stable(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return repr(value)

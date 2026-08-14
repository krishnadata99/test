"""Run state: the blackboard, node records, and checkpointing.

Cross-stage context is held on a shared blackboard rather than threaded through
return values, because the SDLC graph is not a chain -- the release node needs
facts written by requirements, testing and security, none of which are its
direct predecessors in a linear sense.

Every mutation is recorded against the node that made it, so the blackboard is
attributable: for any fact you can answer "which node wrote this, and when".
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .types import Artifact, Decision, NodeStatus, RunStatus, TaskResult


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class NodeRecord:
    node_id: str
    status: NodeStatus = NodeStatus.PENDING
    attempts: int = 0
    started_at: str | None = None
    finished_at: str | None = None
    duration_seconds: float = 0.0
    summary: str = ""
    error: str | None = None
    gate_log: list[dict] = field(default_factory=list)
    artifact_names: list[str] = field(default_factory=list)
    used_fallback: bool = False
    rolled_back: bool = False
    # Fingerprints of the upstream artifacts this node consumed. The re-planner
    # compares these against current values to detect stale downstream work.
    input_fingerprints: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "node_id": self.node_id,
            "status": self.status.value,
            "attempts": self.attempts,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_seconds": round(self.duration_seconds, 4),
            "summary": self.summary,
            "error": self.error,
            "gate_log": self.gate_log,
            "artifact_names": self.artifact_names,
            "used_fallback": self.used_fallback,
            "rolled_back": self.rolled_back,
            "input_fingerprints": self.input_fingerprints,
        }


class RunState:
    """Mutable, thread-safe state for a single orchestration run."""

    def __init__(self, run_id: str, scenario: str, workspace: str) -> None:
        self.run_id = run_id
        self.scenario = scenario
        self.workspace = workspace
        self.status = RunStatus.PENDING
        self.started_at = _now()
        self.finished_at: str | None = None
        self.stop_reason: str | None = None

        self._lock = threading.RLock()
        self._blackboard: dict[str, Any] = {}
        self._provenance: dict[str, dict[str, str]] = {}
        self.nodes: dict[str, NodeRecord] = {}
        self.artifacts: dict[str, Artifact] = {}
        self.decisions: list[Decision] = []
        self.pending_approvals: list[dict] = []
        self.replans: list[dict] = []

    # -- blackboard -------------------------------------------------------

    def put_facts(self, node_id: str, facts: dict[str, Any]) -> None:
        with self._lock:
            for key, value in facts.items():
                self._blackboard[key] = value
                self._provenance[key] = {"written_by": node_id, "at": _now()}

    def blackboard(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._blackboard)

    def fact(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._blackboard.get(key, default)

    def provenance(self) -> dict[str, dict[str, str]]:
        with self._lock:
            return dict(self._provenance)

    # -- nodes ------------------------------------------------------------

    def record(self, node_id: str) -> NodeRecord:
        with self._lock:
            if node_id not in self.nodes:
                self.nodes[node_id] = NodeRecord(node_id=node_id)
            return self.nodes[node_id]

    def set_status(self, node_id: str, status: NodeStatus) -> None:
        with self._lock:
            self.record(node_id).status = status

    def status_of(self, node_id: str) -> NodeStatus:
        with self._lock:
            return self.record(node_id).status

    # -- results ----------------------------------------------------------

    def absorb(self, node_id: str, result: TaskResult) -> None:
        """Commit an agent's output into shared state."""
        with self._lock:
            record = self.record(node_id)
            record.summary = result.summary
            record.error = result.error
            for artifact in result.artifacts:
                self.artifacts[artifact.name] = artifact
                if artifact.name not in record.artifact_names:
                    record.artifact_names.append(artifact.name)
            self.decisions.extend(result.decisions)
            self.put_facts(node_id, result.facts)

    def artifact_fingerprints(self) -> dict[str, str]:
        with self._lock:
            return {name: art.fingerprint for name, art in self.artifacts.items()}

    # -- serialisation ----------------------------------------------------

    def to_dict(self) -> dict:
        with self._lock:
            return {
                "run_id": self.run_id,
                "scenario": self.scenario,
                "workspace": self.workspace,
                "status": self.status.value,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "stop_reason": self.stop_reason,
                "blackboard": _jsonable(self._blackboard),
                "blackboard_provenance": self._provenance,
                "nodes": {nid: rec.to_dict() for nid, rec in self.nodes.items()},
                "artifacts": {name: art.to_dict() for name, art in self.artifacts.items()},
                "decisions": [decision.to_dict() for decision in self.decisions],
                "pending_approvals": self.pending_approvals,
                "replans": self.replans,
            }

    def checkpoint(self, directory: str) -> str:
        """Persist state atomically so a crash cannot corrupt the checkpoint.

        Two details matter under the engine's parallel scheduler, where several
        nodes can complete at once:

        * the temp file name is unique per writer -- a shared ``state.json.tmp``
          lets one thread ``os.replace`` the file another thread is still
          writing, and the loser raises ``FileNotFoundError``;
        * the whole write is serialised on the state lock, so the snapshot
          cannot change halfway through being serialised.
        """
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, "state.json")
        with self._lock:
            snapshot = self.to_dict()
            temporary = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
            try:
                with open(temporary, "w", encoding="utf-8") as handle:
                    json.dump(snapshot, handle, indent=2, sort_keys=False)
                os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):  # pragma: no cover - cleanup path
                    os.remove(temporary)
        return path


def _jsonable(value: Any) -> Any:
    try:
        json.dumps(value)
        return value
    except TypeError:
        if isinstance(value, dict):
            return {key: _jsonable(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [_jsonable(item) for item in value]
        return repr(value)

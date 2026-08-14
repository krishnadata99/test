"""Dynamic re-planning.

Two triggers, both of which a linear task chain cannot express:

**Upstream drift.** A node records the fingerprints of the artifacts it
consumed. If an upstream node later re-runs and produces different content,
every downstream node whose recorded inputs no longer match is invalidated and
re-queued. Nodes whose inputs are unchanged keep their results -- the point is
to redo only what actually went stale.

**Grafting.** An agent can return ``requested_nodes``: work it discovered was
necessary but that was not in the original plan (a clarification loop, an extra
security control). The planner validates the addition against the live graph,
rejecting anything that would introduce a cycle, and rewires downstream nodes
so the new work is a real dependency rather than a dangling extra.
"""

from __future__ import annotations

from dataclasses import dataclass

from .graph import GraphError, TaskGraph
from .state import RunState
from .types import NodeStatus, TaskSpec, TERMINAL_STATUSES


@dataclass
class ReplanOutcome:
    invalidated: list[str]
    added: list[str]
    rejected: list[tuple[str, str]]
    reason: str

    @property
    def changed(self) -> bool:
        return bool(self.invalidated or self.added)

    def to_dict(self) -> dict:
        return {
            "reason": self.reason,
            "invalidated": self.invalidated,
            "added": self.added,
            "rejected": [{"node_id": nid, "why": why} for nid, why in self.rejected],
        }


class Replanner:
    def __init__(self, graph: TaskGraph, state: RunState) -> None:
        self._graph = graph
        self._state = state

    # -- drift ------------------------------------------------------------

    def detect_stale(self, changed_node: str) -> list[str]:
        """Downstream nodes whose recorded inputs no longer match reality."""
        current = self._state.artifact_fingerprints()
        stale: list[str] = []
        for node_id in sorted(self._graph.transitive_dependents(changed_node)):
            record = self._state.record(node_id)
            if record.status not in TERMINAL_STATUSES:
                continue
            if record.status is not NodeStatus.SUCCEEDED:
                continue
            drifted = [
                name
                for name, fingerprint in record.input_fingerprints.items()
                if current.get(name) != fingerprint
            ]
            if drifted:
                stale.append(node_id)
        return stale

    def invalidate(self, changed_node: str) -> ReplanOutcome:
        stale = self.detect_stale(changed_node)
        for node_id in stale:
            record = self._state.record(node_id)
            record.status = NodeStatus.INVALIDATED
            record.summary = f"invalidated: upstream {changed_node} changed"
            record.input_fingerprints = {}
        outcome = ReplanOutcome(
            invalidated=stale,
            added=[],
            rejected=[],
            reason=f"artifacts of {changed_node} changed",
        )
        if outcome.changed:
            self._state.replans.append(outcome.to_dict())
        return outcome

    # -- grafting ---------------------------------------------------------

    def graft(self, requester: str, specs: list[TaskSpec]) -> ReplanOutcome:
        added: list[str] = []
        rejected: list[tuple[str, str]] = []

        for spec in specs:
            if spec.id in self._graph.nodes:
                rejected.append((spec.id, "node id already exists"))
                continue
            # The requesting node is always an implicit dependency: work
            # discovered by a node cannot legitimately precede it.
            if requester not in spec.depends_on:
                spec.depends_on.append(requester)
            try:
                self._graph.add_node(spec)
            except GraphError as exc:
                rejected.append((spec.id, str(exc)))
                continue
            added.append(spec.id)

            # Rewire: anything that used to depend directly on the requester
            # must now also wait for the grafted work, or the new node's output
            # would arrive too late to matter.
            for dependent in self._graph.dependents_of(requester):
                if dependent == spec.id or dependent in added:
                    continue
                try:
                    self._graph.add_dependency(dependent, spec.id)
                except GraphError as exc:  # pragma: no cover - defensive
                    rejected.append((f"{dependent}<-{spec.id}", str(exc)))

        outcome = ReplanOutcome(
            invalidated=[],
            added=added,
            rejected=rejected,
            reason=f"{requester} requested {len(specs)} additional node(s)",
        )
        if outcome.changed or rejected:
            self._state.replans.append(outcome.to_dict())
        return outcome

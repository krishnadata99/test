"""Audit-grade observability.

Two separate concerns, deliberately not merged:

:class:`AuditLog`
    An append-only JSONL stream. Every event carries ``run_id``, monotonically
    increasing ``seq``, and a wall-clock timestamp. Append-only matters: an
    audit trail you can rewrite is not evidence.

:class:`ReliabilityMetrics`
    Derived, queryable numbers -- success rate, retry and rollback frequency,
    MTTR, and end-to-end latency. Computed from recorded events rather than
    incremented ad hoc, so the numbers cannot drift from what actually happened.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class AuditLog:
    def __init__(self, run_id: str, path: str | None = None, echo: bool = False) -> None:
        self.run_id = run_id
        self.path = path
        self.echo = echo
        self._lock = threading.Lock()
        self._seq = 0
        self._events: list[dict] = []
        if path:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            # Truncate once at construction; every later write appends.
            open(path, "w", encoding="utf-8").close()

    def emit(self, event: str, **fields: Any) -> dict:
        with self._lock:
            self._seq += 1
            record = {
                "seq": self._seq,
                "ts": _now_iso(),
                "run_id": self.run_id,
                "event": event,
                **fields,
            }
            self._events.append(record)
            if self.path:
                with open(self.path, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(record, default=str) + "\n")
            if self.echo:
                print(_render(record))
            return record

    def events(self, event: str | None = None) -> list[dict]:
        with self._lock:
            if event is None:
                return list(self._events)
            return [record for record in self._events if record["event"] == event]


def _render(record: dict) -> str:
    """Human-readable one-liner for console echo."""
    icons = {
        "run.start": "▶", "run.finish": "■",
        "node.start": "·", "node.success": "✔", "node.failure": "✘",
        "node.retry": "↻", "node.skip": "–", "node.blocked": "⊘",
        "node.rollback": "⟲", "node.invalidated": "≠",
        "gate.pass": "  ✓", "gate.fail": "  ✗",
        "policy.decision": "  §", "approval.request": "  ?",
        "approval.granted": "  ✔", "approval.denied": "  ✘",
        "replan.triggered": "⟳", "replan.node_added": "  +",
        "safe_stop": "⏸",
    }
    icon = icons.get(record["event"], " ")
    detail = {
        key: value
        for key, value in record.items()
        if key not in {"seq", "ts", "run_id", "event"}
    }
    rendered = " ".join(f"{key}={value}" for key, value in detail.items())
    return f"{icon} {record['event']:<20} {rendered}"


# --------------------------------------------------------------------------
# Reliability metrics
# --------------------------------------------------------------------------


@dataclass
class NodeTiming:
    node_id: str
    attempts: int = 0
    retries: int = 0
    rolled_back: bool = False
    used_fallback: bool = False
    succeeded: bool = False
    duration_seconds: float = 0.0
    # Seconds between the first failed attempt and eventual success. This is
    # the orchestrator's MTTR: how long a node stayed broken before recovery.
    first_failure_at: float | None = None
    recovered_at: float | None = None

    @property
    def time_to_recovery(self) -> float | None:
        if self.first_failure_at is None or self.recovered_at is None:
            return None
        return max(0.0, self.recovered_at - self.first_failure_at)


@dataclass
class ReliabilityMetrics:
    started_at: float = field(default_factory=time.monotonic)
    finished_at: float | None = None
    timings: dict[str, NodeTiming] = field(default_factory=dict)
    approvals_requested: int = 0
    approvals_granted: int = 0
    policy_denials: int = 0
    replans: int = 0
    nodes_skipped: int = 0
    nodes_blocked: int = 0

    def timing(self, node_id: str) -> NodeTiming:
        return self.timings.setdefault(node_id, NodeTiming(node_id=node_id))

    def record_attempt(self, node_id: str) -> None:
        timing = self.timing(node_id)
        timing.attempts += 1
        if timing.attempts > 1:
            timing.retries += 1

    def record_failure(self, node_id: str) -> None:
        timing = self.timing(node_id)
        if timing.first_failure_at is None:
            timing.first_failure_at = time.monotonic()

    def record_success(self, node_id: str, duration: float) -> None:
        timing = self.timing(node_id)
        timing.succeeded = True
        timing.duration_seconds = duration
        if timing.first_failure_at is not None and timing.recovered_at is None:
            timing.recovered_at = time.monotonic()

    def finish(self) -> None:
        self.finished_at = time.monotonic()

    # -- derived ----------------------------------------------------------

    def summary(self) -> dict[str, Any]:
        executed = [timing for timing in self.timings.values() if timing.attempts > 0]
        total_attempts = sum(timing.attempts for timing in executed)
        succeeded = [timing for timing in executed if timing.succeeded]
        recoveries = [
            timing.time_to_recovery
            for timing in executed
            if timing.time_to_recovery is not None
        ]
        end_to_end = (self.finished_at or time.monotonic()) - self.started_at
        return {
            "nodes_executed": len(executed),
            "nodes_succeeded": len(succeeded),
            "nodes_skipped": self.nodes_skipped,
            "nodes_blocked": self.nodes_blocked,
            "success_rate": round(len(succeeded) / len(executed), 4) if executed else 0.0,
            "total_attempts": total_attempts,
            "retry_count": sum(timing.retries for timing in executed),
            "retry_frequency": (
                round(sum(timing.retries for timing in executed) / total_attempts, 4)
                if total_attempts else 0.0
            ),
            "rollback_count": sum(1 for timing in executed if timing.rolled_back),
            "rollback_frequency": (
                round(sum(1 for timing in executed if timing.rolled_back) / len(executed), 4)
                if executed else 0.0
            ),
            "fallback_count": sum(1 for timing in executed if timing.used_fallback),
            "mttr_seconds": round(sum(recoveries) / len(recoveries), 4) if recoveries else 0.0,
            "recovered_nodes": len(recoveries),
            "end_to_end_seconds": round(end_to_end, 4),
            "slowest_node": (
                max(executed, key=lambda timing: timing.duration_seconds).node_id
                if executed else None
            ),
            "approvals_requested": self.approvals_requested,
            "approvals_granted": self.approvals_granted,
            "policy_denials": self.policy_denials,
            "replans": self.replans,
        }

    def per_node(self) -> list[dict]:
        return [
            {
                "node_id": timing.node_id,
                "attempts": timing.attempts,
                "retries": timing.retries,
                "succeeded": timing.succeeded,
                "used_fallback": timing.used_fallback,
                "rolled_back": timing.rolled_back,
                "duration_seconds": round(timing.duration_seconds, 4),
                "time_to_recovery_seconds": (
                    round(timing.time_to_recovery, 4)
                    if timing.time_to_recovery is not None else None
                ),
            }
            for timing in sorted(self.timings.values(), key=lambda item: item.node_id)
        ]


def trace_tree(events: Iterable[dict]) -> str:
    """Render an audit stream as an indented, human-readable trace."""
    lines: list[str] = []
    for record in events:
        lines.append(_render(record))
    return "\n".join(lines)

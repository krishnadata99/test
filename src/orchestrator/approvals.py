"""Human approval checkpoints.

Three brokers implement one interface so the same graph runs interactively, in
CI, and in tests:

``InteractiveApprovalBroker``
    Prompts a human on stdin. Used from the CLI.

``PreseededApprovalBroker``
    Reads decisions from a JSON file written ahead of time. This is how a
    human's approvals survive a safe-stop: the run halts, a person edits the
    approvals file, and the run resumes from its checkpoint.

``HaltingApprovalBroker``
    Never approves; instead it halts the run and records what is waiting. The
    correct default for unattended execution -- silence is not consent.

``AutoApprovalBroker`` exists for tests only and is never selected by the CLI,
so a demo can never accidentally rubber-stamp a real approval gate.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Protocol

from .policy import PolicyDecision
from .types import TaskSpec


@dataclass
class ApprovalRequest:
    run_id: str
    node_id: str
    stage: str
    description: str
    impact: str
    policy_reason: str

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "node_id": self.node_id,
            "stage": self.stage,
            "description": self.description,
            "impact": self.impact,
            "policy_reason": self.policy_reason,
        }


@dataclass
class ApprovalResponse:
    approved: bool
    approver: str
    note: str = ""
    # True when no human was available and the run must halt rather than guess.
    deferred: bool = False

    def to_dict(self) -> dict:
        return {
            "approved": self.approved,
            "approver": self.approver,
            "note": self.note,
            "deferred": self.deferred,
        }


class ApprovalBroker(Protocol):
    name: str

    def request(self, request: ApprovalRequest) -> ApprovalResponse: ...


class HaltingApprovalBroker:
    """Defers every request, halting the run for a human to pick up later."""

    name = "halting"

    def request(self, request: ApprovalRequest) -> ApprovalResponse:
        return ApprovalResponse(
            approved=False,
            approver="none",
            note="no approver available; run halted for human review",
            deferred=True,
        )


class AutoApprovalBroker:
    """Test-only broker. Approves everything and says so in the audit trail."""

    name = "auto"

    def __init__(self, approver: str = "test-harness") -> None:
        self._approver = approver

    def request(self, request: ApprovalRequest) -> ApprovalResponse:
        return ApprovalResponse(
            approved=True,
            approver=self._approver,
            note="AUTO-APPROVED (non-production broker)",
        )


class PreseededApprovalBroker:
    """Reads approvals from a JSON file.

    File shape::

        {"node_id": {"approved": true, "approver": "alice", "note": "..."}}

    An entry that is absent is *deferred*, not denied: the operator simply has
    not answered yet.
    """

    name = "preseeded"

    def __init__(self, path: str) -> None:
        self._path = path
        self._decisions: dict[str, dict] = {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as handle:
                self._decisions = json.load(handle)

    def request(self, request: ApprovalRequest) -> ApprovalResponse:
        entry = self._decisions.get(request.node_id)
        if entry is None:
            return ApprovalResponse(
                approved=False,
                approver="none",
                note=f"no decision for {request.node_id!r} in {self._path}",
                deferred=True,
            )
        return ApprovalResponse(
            approved=bool(entry.get("approved")),
            approver=str(entry.get("approver", "unknown")),
            note=str(entry.get("note", "")),
        )


class InteractiveApprovalBroker:
    """Prompts on stdin. Anything other than an explicit 'y' is a refusal."""

    name = "interactive"

    def __init__(self, approver: str | None = None) -> None:
        self._approver = approver or os.environ.get("USER", "operator")

    def request(self, request: ApprovalRequest) -> ApprovalResponse:
        print("\n" + "=" * 72)
        print(f"APPROVAL REQUIRED  run={request.run_id}  node={request.node_id}")
        print(f"  stage       : {request.stage}")
        print(f"  impact      : {request.impact}")
        print(f"  description : {request.description}")
        print(f"  policy      : {request.policy_reason}")
        print("=" * 72)
        try:
            answer = input("Approve? [y/N/s=stop run] ").strip().lower()
        except EOFError:
            return ApprovalResponse(
                approved=False, approver="none",
                note="stdin unavailable; deferring", deferred=True,
            )
        if answer == "s":
            return ApprovalResponse(
                approved=False, approver=self._approver,
                note="operator requested a safe stop", deferred=True,
            )
        approved = answer == "y"
        return ApprovalResponse(
            approved=approved,
            approver=self._approver,
            note="approved at console" if approved else "declined at console",
        )


def build_broker(kind: str, *, approvals_file: str | None = None) -> ApprovalBroker:
    if kind == "interactive":
        return InteractiveApprovalBroker()
    if kind == "preseeded":
        if not approvals_file:
            raise ValueError("preseeded broker requires --approvals-file")
        return PreseededApprovalBroker(approvals_file)
    if kind == "halt":
        return HaltingApprovalBroker()
    if kind == "auto":
        return AutoApprovalBroker(approver="cli-auto")
    raise ValueError(f"unknown approval broker {kind!r}")


def approval_request_from_spec(
    run_id: str, spec: TaskSpec, decision: PolicyDecision
) -> ApprovalRequest:
    return ApprovalRequest(
        run_id=run_id,
        node_id=spec.id,
        stage=spec.stage,
        description=spec.description,
        impact=spec.impact.value,
        policy_reason=f"{decision.rule}: {decision.reason}",
    )

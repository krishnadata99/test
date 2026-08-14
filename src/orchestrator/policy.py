"""Policy guardrails: security, compliance and change control.

Evaluated by the engine *before* a node runs and again on its output. Rules are
data-driven and ordered by severity: a single DENY beats any number of ALLOWs,
and REQUIRE_APPROVAL escalates a node to a human even if the run's autonomy
level would otherwise let it through.

This is the layer that bounds agent autonomy. An agent cannot opt out of it,
because the agent never sees it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Callable

from .types import Autonomy, Impact, TaskResult, TaskSpec


class Effect(str, Enum):
    ALLOW = "allow"
    REQUIRE_APPROVAL = "require_approval"
    DENY = "deny"


_SEVERITY = {Effect.ALLOW: 0, Effect.REQUIRE_APPROVAL: 1, Effect.DENY: 2}


@dataclass
class PolicyDecision:
    effect: Effect
    rule: str
    reason: str

    @property
    def denied(self) -> bool:
        return self.effect is Effect.DENY

    @property
    def needs_approval(self) -> bool:
        return self.effect is Effect.REQUIRE_APPROVAL

    def to_dict(self) -> dict:
        return {"effect": self.effect.value, "rule": self.rule, "reason": self.reason}


@dataclass
class PolicyRule:
    name: str
    domain: str  # security | compliance | change_control | autonomy
    description: str
    evaluate: Callable[["PolicyContext"], PolicyDecision | None]


@dataclass
class PolicyContext:
    spec: TaskSpec
    autonomy: Autonomy
    blackboard: dict
    result: TaskResult | None = None
    phase: str = "pre"  # "pre" or "post"


def _allow(rule: str, reason: str) -> PolicyDecision:
    return PolicyDecision(Effect.ALLOW, rule, reason)


def _approve(rule: str, reason: str) -> PolicyDecision:
    return PolicyDecision(Effect.REQUIRE_APPROVAL, rule, reason)


def _deny(rule: str, reason: str) -> PolicyDecision:
    return PolicyDecision(Effect.DENY, rule, reason)


# --------------------------------------------------------------------------
# Rules
# --------------------------------------------------------------------------


def _autonomy_threshold(context: PolicyContext) -> PolicyDecision | None:
    """Map the operator's autonomy setting onto per-node impact."""
    if context.phase != "pre":
        return None
    thresholds = {
        Autonomy.MANUAL: {Impact.LOW, Impact.MEDIUM, Impact.HIGH, Impact.CRITICAL},
        Autonomy.SUPERVISED: {Impact.HIGH, Impact.CRITICAL},
        Autonomy.AUTONOMOUS: {Impact.CRITICAL},
        Autonomy.UNATTENDED: set(),
    }
    if context.spec.impact in thresholds[context.autonomy]:
        return _approve(
            "autonomy.impact_threshold",
            f"impact={context.spec.impact.value} requires approval at autonomy={context.autonomy.value}",
        )
    if context.autonomy is Autonomy.UNATTENDED and context.spec.impact is Impact.CRITICAL:
        return _deny(
            "autonomy.unattended_critical",
            "critical-impact node cannot run unattended without a human present",
        )
    return None


def _no_secrets_in_artifacts(context: PolicyContext) -> PolicyDecision | None:
    """Refuse to emit an artifact that looks like it contains a credential."""
    if context.phase != "post" or context.result is None:
        return None
    markers = (
        "ghp_", "github_pat_", "aws_secret_access_key", "-----begin private key-----",
        "sk-ant-", "password=", "authorization: bearer ",
    )
    for artifact in context.result.artifacts:
        body = (artifact.content or "").lower()
        for marker in markers:
            if marker in body:
                return _deny(
                    "security.no_secrets_in_artifacts",
                    f"artifact {artifact.name!r} appears to contain a credential ({marker!r})",
                )
    return None


def _pii_retention(context: PolicyContext) -> PolicyDecision | None:
    """Compliance: the product must not persist raw IP addresses."""
    if context.phase != "post" or context.result is None:
        return None
    if context.result.facts.get("stores_raw_pii") is True:
        return _deny(
            "compliance.pii_minimisation",
            "design persists raw personal data; only salted-hashed identifiers are permitted",
        )
    return None


def _public_api_change_control(context: PolicyContext) -> PolicyDecision | None:
    """Change control: touching the public API contract needs a human."""
    if context.phase != "pre":
        return None
    if "public_api" in context.spec.tags:
        return _approve(
            "change_control.public_api",
            "node modifies the public API contract; requires change-control approval",
        )
    return None


def _destructive_operations(context: PolicyContext) -> PolicyDecision | None:
    """Never let an agent perform an irreversible destructive action."""
    if context.phase != "pre":
        return None
    if "destructive" in context.spec.tags and "reversible" not in context.spec.tags:
        return _deny(
            "change_control.irreversible",
            "node is tagged destructive with no compensation path",
        )
    if "destructive" in context.spec.tags:
        return _approve(
            "change_control.destructive",
            "reversible destructive action requires explicit approval",
        )
    return None


def _release_requires_evidence(context: PolicyContext) -> PolicyDecision | None:
    """Compliance: a release cannot be cut without test and security evidence."""
    if context.phase != "pre" or context.spec.stage != "release":
        return None
    missing = [
        name
        for name in ("test_report", "security_review")
        if name not in (context.blackboard.get("artifact_names") or [])
    ]
    if missing:
        return _deny(
            "compliance.release_evidence",
            f"release blocked; missing evidence artifacts: {', '.join(missing)}",
        )
    return None


DEFAULT_RULES: list[PolicyRule] = [
    PolicyRule("autonomy.impact_threshold", "autonomy",
               "Escalate nodes whose impact exceeds the run's autonomy level.",
               _autonomy_threshold),
    PolicyRule("security.no_secrets_in_artifacts", "security",
               "Block artifacts containing credential-shaped strings.",
               _no_secrets_in_artifacts),
    PolicyRule("compliance.pii_minimisation", "compliance",
               "Block designs that persist raw personal data.",
               _pii_retention),
    PolicyRule("change_control.public_api", "change_control",
               "Public API changes require change-control approval.",
               _public_api_change_control),
    PolicyRule("change_control.irreversible", "change_control",
               "Destructive nodes need a compensation path and an approval.",
               _destructive_operations),
    PolicyRule("compliance.release_evidence", "compliance",
               "Releases require test and security evidence.",
               _release_requires_evidence),
]


@dataclass
class PolicyEngine:
    rules: list[PolicyRule] = field(default_factory=lambda: list(DEFAULT_RULES))

    def evaluate(self, context: PolicyContext) -> tuple[PolicyDecision, list[PolicyDecision]]:
        """Return the winning decision plus every decision that fired.

        Returning all of them (not just the winner) is what makes the audit log
        useful: "approved despite rule X also matching" is a question auditors
        actually ask.
        """
        fired: list[PolicyDecision] = []
        for rule in self.rules:
            decision = rule.evaluate(context)
            if decision is not None:
                fired.append(decision)
        if not fired:
            return _allow("default", "no policy rule matched"), []
        winner = max(fired, key=lambda decision: _SEVERITY[decision.effect])
        return winner, fired

    def describe(self) -> list[dict]:
        return [
            {"name": rule.name, "domain": rule.domain, "description": rule.description}
            for rule in self.rules
        ]

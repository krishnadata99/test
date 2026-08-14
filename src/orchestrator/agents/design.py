"""Design-stage agents: architecture decision records and interface contracts."""

from __future__ import annotations

import os

from ..types import Artifact, TaskResult
from .base import AgentContext, BaseAgent, register

_ADRS = [
    {
        "id": "ADR-001",
        "title": "Random short codes, not sequential base62",
        "decision": (
            "Generate 7-character codes from `secrets`, and rely on a UNIQUE constraint "
            "plus a bounded retry loop for collision handling."
        ),
        "context": (
            "Sequential base62 codes are dense and cheap, but they are enumerable: an "
            "attacker can walk the keyspace and harvest every link, including ones the "
            "creator believed were unlisted."
        ),
        "consequences": (
            "Slightly lower keyspace density and a small collision-retry cost. "
            "62^7 is ~3.5e12, so at 10^9 links the collision probability per insert is "
            "still under 0.03%. The base62 codec is retained for migrating an existing "
            "integer keyspace."
        ),
        "alternatives": [
            "Sequential base62 (rejected: enumerable)",
            "UUIDv4 (rejected: 36 characters defeats the purpose of a shortener)",
            "Hash of the target URL (rejected: leaks that two users shortened the same URL, "
            "and makes per-user expiry impossible)",
        ],
    },
    {
        "id": "ADR-002",
        "title": "302 redirects, never 301",
        "decision": "Resolve links with HTTP 302 and `Cache-Control: no-store`.",
        "context": (
            "A 301 is cached indefinitely by browsers and intermediaries. Once cached, "
            "the service never sees the click again."
        ),
        "consequences": (
            "Every click reaches the service, so analytics are complete and a deleted "
            "link actually stops resolving. The cost is that we cannot offload repeat "
            "traffic to the browser cache; a CDN with short TTLs is the scaling answer."
        ),
        "alternatives": ["301 permanent (rejected: breaks analytics and deletion)"],
    },
    {
        "id": "ADR-003",
        "title": "Soft delete; short codes are never reused",
        "decision": "Deletion stamps `deleted_at`; the row and its click history remain.",
        "context": (
            "Reusing a freed code would silently redirect existing in-the-wild links to a "
            "new destination -- a link-hijacking primitive."
        ),
        "consequences": (
            "Storage grows monotonically and needs an archival policy. In exchange, a 410 "
            "cleanly distinguishes 'was here, now gone' from 'never existed', and the "
            "click audit trail survives deletion."
        ),
        "alternatives": [
            "Hard delete with code reuse (rejected: hijacking risk)",
            "Hard delete without reuse (rejected: destroys the analytics audit trail)",
        ],
    },
    {
        "id": "ADR-004",
        "title": "Store pseudonymous visitor hashes, never raw IPs",
        "decision": (
            "Persist `sha256(salt || ip || ua_family)[:32]` and a coarse UA family; "
            "discard the raw IP and raw User-Agent."
        ),
        "context": (
            "Unique-visitor counting does not require a personal identifier, and storing "
            "one turns an analytics table into a regulated data store."
        ),
        "consequences": (
            "Unique counts are approximate under NAT and are not reversible for support "
            "investigations. Rotating the salt erases historical linkage, which is the "
            "mechanism behind the retention policy. This is enforced by the "
            "`compliance.pii_minimisation` policy rule, not by convention."
        ),
        "alternatives": [
            "Store raw IPs (rejected: policy-denied)",
            "Store nothing (rejected: no unique-visitor metric at all)",
        ],
    },
    {
        "id": "ADR-005",
        "title": "Validation is a single choke point, and does not resolve DNS",
        "decision": (
            "All target-URL guardrails live in `validation.normalize_and_validate`; "
            "hostnames are not resolved at validation time."
        ),
        "context": (
            "Resolving a hostname to check for private IPs is a TOCTOU race -- the name "
            "can re-resolve to 127.0.0.1 after the check passes."
        ),
        "consequences": (
            "Literal-IP SSRF is blocked here; DNS-rebinding SSRF must be blocked at the "
            "egress layer. Recorded as an accepted, documented gap rather than a check "
            "that only looks like protection."
        ),
        "alternatives": [
            "Resolve and check at validation time (rejected: TOCTOU, plus a DNS dependency "
            "on the write path)",
        ],
    },
]


@register("solution_architect")
class SolutionArchitect(BaseAgent):
    """Emit ADRs and register the key facts downstream stages gate on."""

    def execute(self, context: AgentContext) -> TaskResult:
        if not context.fact("problem_statement"):
            return TaskResult.failure(
                "no problem statement to design against",
                "validation: problem_statement missing from the blackboard",
            )

        body = _render_adrs()
        path = _write(context, "architecture-decisions.md", body)

        decisions = [
            context.decision(
                summary=adr["title"],
                rationale=adr["context"] + " " + adr["consequences"],
                alternatives=adr["alternatives"],
                derived_from=["requirements"],
            )
            for adr in _ADRS
        ]

        return TaskResult(
            ok=True,
            summary=f"recorded {len(_ADRS)} architecture decisions",
            artifacts=[
                Artifact(
                    name="architecture_decision_records",
                    kind="document",
                    path=path,
                    content=body,
                    metadata={"count": len(_ADRS)},
                )
            ],
            decisions=decisions,
            facts={
                "adr_ids": [adr["id"] for adr in _ADRS],
                # Consumed by the compliance policy rule; asserting it here means
                # a design that changed this would be denied, not merely noticed.
                "stores_raw_pii": False,
                "redirect_status": 302,
                "delete_strategy": "soft",
            },
            metrics={"adr_count": float(len(_ADRS))},
        )


def _render_adrs() -> str:
    lines = [
        "# Architecture decision records",
        "",
        "Generated by the `solution_architect` agent. Each record states the decision,",
        "the forces behind it, what it costs, and what was rejected.",
        "",
    ]
    for adr in _ADRS:
        lines += [
            f"## {adr['id']}: {adr['title']}",
            "",
            "**Decision.** " + adr["decision"],
            "",
            "**Context.** " + adr["context"],
            "",
            "**Consequences.** " + adr["consequences"],
            "",
            "**Alternatives considered.**",
            "",
        ]
        lines += [f"- {alternative}" for alternative in adr["alternatives"]]
        lines.append("")
    return "\n".join(lines)


def _write(context: AgentContext, filename: str, body: str) -> str:
    directory = os.path.join(context.output_dir, "artifacts")
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, filename)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(body)
    return path

"""Greenfield scenario: build the URL shortener from a clear requirement.

Graph shape (the point of this scenario is that it is not a chain)::

    req ── decompose ── design ── schema ─┬─ tests ────┐
                                          ├─ security ─┼── release
                                          └─ docs ─────┘
                             smoke ───────────────────┘

``tests``, ``security`` and ``docs`` fan out from the schema node and run
concurrently; ``release`` is a four-way synchronisation barrier that also waits
on the independent ``smoke`` branch.
"""

from __future__ import annotations

from ..graph import TaskGraph
from ..types import Impact, RetryPolicy, TaskSpec

REQUIREMENT = (
    "Build a URL shortener service with a REST API. Callers can shorten an http(s) URL "
    "and receive a short code, optionally choosing a custom alias and a TTL. Following a "
    "short code redirects to the target and records a click. Per-link click analytics are "
    "available, links can be deleted, and the service exposes liveness, readiness and "
    "metrics endpoints."
)

ACCEPTANCE = [
    "POST /api/v1/links returns 201 with a short_url for a valid http(s) target",
    "GET /{code} returns 302 to the target and records exactly one click",
    "A deleted or expired code returns 410; an unknown code returns 404",
    "A duplicate custom alias returns 409",
    "Replaying an Idempotency-Key with the same body returns the original code",
    "Non-http(s) schemes and private-network targets are rejected with 422",
    "GET /api/v1/links/{code}/stats reports total clicks, unique visitors and a daily series",
]


def build() -> tuple[TaskGraph, dict]:
    specs = [
        TaskSpec(
            id="req-analyse",
            stage="requirements",
            description="Normalise the requirement into an engineering problem statement",
            agent="requirements_analyst",
            impact=Impact.LOW,
            exit_gates=["produced_artifacts"],
            params={"requirement": REQUIREMENT, "acceptance_criteria": ACCEPTANCE},
        ),
        TaskSpec(
            id="req-decompose",
            stage="requirements",
            description="Decompose into sequenced tasks with dependencies",
            agent="task_decomposer",
            depends_on=["req-analyse"],
            impact=Impact.LOW,
            entry_gates=["requirements_are_unambiguous"],
            exit_gates=["produced_artifacts"],
        ),
        TaskSpec(
            id="design-adr",
            stage="design",
            description="Record architecture decisions and their rejected alternatives",
            agent="solution_architect",
            depends_on=["req-decompose"],
            impact=Impact.MEDIUM,
            entry_gates=["requirements_are_unambiguous"],
            exit_gates=["produced_artifacts"],
        ),
        TaskSpec(
            id="impl-schema",
            stage="implementation",
            description="Generate the OpenAPI contract from the live application",
            agent="api_schema_generator",
            depends_on=["design-adr"],
            impact=Impact.HIGH,          # touches the published contract
            tags=["public_api"],
            entry_gates=["design_approved"],
            exit_gates=["schema_is_valid", "produced_artifacts"],
            retry=RetryPolicy(max_attempts=3, backoff_seconds=0.2),
            compensation_agent="artifact_compensator",
            params={"artifacts": ["openapi_schema"]},
        ),
        TaskSpec(
            id="impl-smoke",
            stage="implementation",
            description="Drive the service end-to-end in-process",
            agent="integration_smoke_agent",
            depends_on=["design-adr"],   # sibling of the schema node, not downstream
            impact=Impact.LOW,
            exit_gates=["produced_artifacts"],
            retry=RetryPolicy(max_attempts=2, backoff_seconds=0.2),
        ),
        TaskSpec(
            id="verify-tests",
            stage="testing",
            description="Run the automated test suite",
            agent="test_runner",
            depends_on=["impl-schema"],
            impact=Impact.LOW,
            exit_gates=["tests_pass", "produced_artifacts"],
            retry=RetryPolicy(max_attempts=2, backoff_seconds=0.5),
            params={"test_path": "tests"},
        ),
        TaskSpec(
            id="verify-security",
            stage="testing",
            description="Static AST security review of the product source",
            agent="security_reviewer",
            depends_on=["impl-schema"],
            impact=Impact.MEDIUM,
            exit_gates=["no_critical_findings", "produced_artifacts"],
            params={"source_root": "src/shortener"},
        ),
        TaskSpec(
            id="docs-api",
            stage="documentation",
            description="Generate the API reference from the OpenAPI contract",
            agent="documentation_writer",
            depends_on=["impl-schema"],
            impact=Impact.LOW,
            exit_gates=["docs_cover_public_api", "produced_artifacts"],
            compensation_agent="artifact_compensator",
            params={"artifacts": ["api_reference"]},
        ),
        TaskSpec(
            id="release-readiness",
            stage="release",
            description="Assemble the release evidence package and assess readiness",
            agent="release_manager",
            depends_on=["verify-tests", "verify-security", "docs-api", "impl-smoke"],
            impact=Impact.CRITICAL,      # the human decision point
            exit_gates=["release_readiness_met", "produced_artifacts"],
        ),
    ]

    seed = {
        "mode": "greenfield",
        "requirement": REQUIREMENT,
        "acceptance_criteria": ACCEPTANCE,
    }
    return TaskGraph.from_specs("greenfield", specs), seed

"""Brownfield scenario: change an existing service safely.

The requirement is an enhancement to code that already exists, so the graph
gains two nodes ahead of any implementation work:

``bf-impact``
    Real import-graph analysis producing the blast radius. The
    ``has_impact_analysis`` entry gate on every later node means no
    implementation can start before this lands.

``bf-baseline``
    Records the green test baseline *before* any change, so a later failure is
    attributable.

The impact analysis reports that `api` and `app` are affected, which trips the
``change_control.public_api`` policy rule and forces a human approval before
the contract is regenerated.
"""

from __future__ import annotations

from ..graph import TaskGraph
from ..types import Impact, RetryPolicy, TaskSpec

REQUIREMENT = (
    "Enhance the existing URL shortener: expose per-link click analytics including unique "
    "visitors and a daily time series, and protect the write path with per-client rate "
    "limiting. Do not break existing redirect behaviour or the published API contract."
)

ACCEPTANCE = [
    "GET /api/v1/links/{code}/stats returns total clicks, unique visitors and a 30-day series",
    "Analytics must not persist raw IP addresses",
    "Write endpoints return 429 with Retry-After once a client exceeds its bucket",
    "Health, readiness and metrics endpoints remain reachable while a client is throttled",
    "All pre-existing tests still pass",
]


def build() -> tuple[TaskGraph, dict]:
    specs = [
        TaskSpec(
            id="req-analyse",
            stage="requirements",
            description="Normalise the enhancement request",
            agent="requirements_analyst",
            impact=Impact.LOW,
            exit_gates=["produced_artifacts"],
            params={"requirement": REQUIREMENT, "acceptance_criteria": ACCEPTANCE},
        ),
        TaskSpec(
            id="bf-impact",
            stage="analysis",
            description="Map the blast radius via reverse import reachability",
            agent="codebase_analyst",
            depends_on=["req-analyse"],
            impact=Impact.LOW,
            entry_gates=["is_brownfield", "requirements_are_unambiguous"],
            exit_gates=["produced_artifacts"],
            params={
                "package": "shortener",
                "change_targets": ["analytics", "ratelimit", "storage"],
            },
        ),
        TaskSpec(
            id="bf-baseline",
            stage="analysis",
            description="Capture the regression baseline before touching anything",
            agent="regression_baseline",
            depends_on=["bf-impact"],
            impact=Impact.LOW,
            entry_gates=["has_impact_analysis"],
            exit_gates=["produced_artifacts"],
            retry=RetryPolicy(max_attempts=2, backoff_seconds=0.5),
            params={"test_path": "tests"},
        ),
        TaskSpec(
            id="req-decompose",
            stage="requirements",
            description="Decompose the enhancement against the impact map",
            agent="task_decomposer",
            depends_on=["bf-impact"],
            impact=Impact.LOW,
            entry_gates=["has_impact_analysis"],
            exit_gates=["produced_artifacts"],
        ),
        TaskSpec(
            id="design-adr",
            stage="design",
            description="Record the decisions this enhancement depends on",
            agent="solution_architect",
            depends_on=["req-decompose"],
            impact=Impact.MEDIUM,
            exit_gates=["produced_artifacts"],
        ),
        TaskSpec(
            id="impl-schema",
            stage="implementation",
            description="Regenerate the API contract and check it against the impact map",
            agent="api_schema_generator",
            depends_on=["design-adr", "bf-baseline"],  # join: design AND a green baseline
            impact=Impact.HIGH,
            tags=["public_api"],
            entry_gates=["has_impact_analysis", "design_approved"],
            exit_gates=["schema_is_valid"],
            retry=RetryPolicy(max_attempts=3, backoff_seconds=0.2),
            compensation_agent="artifact_compensator",
            params={"artifacts": ["openapi_schema"]},
        ),
        TaskSpec(
            id="impl-analytics-control",
            stage="implementation",
            description="Verify the abuse controls the enhancement promises",
            agent="security_control_verifier",
            depends_on=["impl-schema"],
            impact=Impact.MEDIUM,
            exit_gates=["produced_artifacts"],
            retry=RetryPolicy(max_attempts=2, backoff_seconds=0.2),
            params={"control": "rate_limiting"},
        ),
        TaskSpec(
            id="impl-smoke",
            stage="implementation",
            description="End-to-end lifecycle smoke against the changed service",
            agent="integration_smoke_agent",
            depends_on=["impl-schema"],
            impact=Impact.LOW,
            exit_gates=["produced_artifacts"],
            retry=RetryPolicy(max_attempts=2, backoff_seconds=0.2),
        ),
        TaskSpec(
            id="verify-tests",
            stage="testing",
            description="Run the suite and compare against the recorded baseline",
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
            description="Static security review of the impacted package",
            agent="security_reviewer",
            depends_on=["impl-schema"],
            impact=Impact.MEDIUM,
            exit_gates=["no_critical_findings"],
            params={"source_root": "src/shortener"},
        ),
        TaskSpec(
            id="docs-api",
            stage="documentation",
            description="Regenerate the API reference so docs cannot drift",
            agent="documentation_writer",
            depends_on=["impl-schema"],
            impact=Impact.LOW,
            exit_gates=["docs_cover_public_api"],
            compensation_agent="artifact_compensator",
            params={"artifacts": ["api_reference"]},
        ),
        TaskSpec(
            id="release-readiness",
            stage="release",
            description="Assess release readiness for the enhancement",
            agent="release_manager",
            depends_on=[
                "verify-tests", "verify-security", "docs-api",
                "impl-smoke", "impl-analytics-control",
            ],
            impact=Impact.CRITICAL,
            exit_gates=["release_readiness_met", "produced_artifacts"],
        ),
    ]

    seed = {
        "mode": "brownfield",
        "requirement": REQUIREMENT,
        "acceptance_criteria": ACCEPTANCE,
    }
    return TaskGraph.from_specs("brownfield", specs), seed

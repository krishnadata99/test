"""Ambiguous scenario: an under-specified requirement.

The brief is "make our links safer and handle abuse better, fast" -- three
undefined terms and no acceptance criteria. This scenario exercises the parts
of the orchestrator that a well-specified requirement never reaches:

1. ``req-analyse`` detects the ambiguity and writes ``open_questions``.
2. The ``requirements_are_unambiguous`` entry gate blocks everything downstream.
3. ``req-clarify`` requests a **safe stop** rather than guessing. The run halts
   with a checkpoint on disk and exits with a distinct status.
4. Re-run with ``--clarifications answers.json``. The broker resolves the
   questions and **grafts new nodes into the live graph** -- work that could not
   have been planned before a human said what "safer" meant.
5. The re-planner rewires the downstream nodes so the grafted work is a real
   dependency, then execution continues.

Run it twice to see both halves::

    python -m orchestrator run ambiguous
    python -m orchestrator run ambiguous --clarifications examples/clarifications.json
"""

from __future__ import annotations

from ..graph import TaskGraph
from ..types import Impact, RetryPolicy, TaskSpec

REQUIREMENT = (
    "Make our links safer and handle abuse better. It should be fast and scalable, "
    "and we need it soon."
)


def build() -> tuple[TaskGraph, dict]:
    specs = [
        TaskSpec(
            id="req-analyse",
            stage="requirements",
            description="Interpret the brief and surface what is under-specified",
            agent="requirements_analyst",
            impact=Impact.LOW,
            exit_gates=["produced_artifacts"],
            params={"requirement": REQUIREMENT, "acceptance_criteria": []},
        ),
        TaskSpec(
            id="req-clarify",
            stage="requirements",
            description="Resolve open questions with a human, or safe-stop",
            agent="clarification_broker",
            depends_on=["req-analyse"],
            impact=Impact.MEDIUM,
            # No retry: re-asking an unanswered question cannot change the
            # answer, and would only add latency before the inevitable stop.
            retry=RetryPolicy(max_attempts=1),
        ),
        TaskSpec(
            id="req-decompose",
            stage="requirements",
            description="Decompose only once the scope is pinned down",
            agent="task_decomposer",
            depends_on=["req-clarify"],
            impact=Impact.LOW,
            entry_gates=["requirements_are_unambiguous"],
            exit_gates=["produced_artifacts"],
        ),
        TaskSpec(
            id="design-adr",
            stage="design",
            description="Record the decisions the clarified scope implies",
            agent="solution_architect",
            depends_on=["req-decompose"],
            impact=Impact.MEDIUM,
            entry_gates=["requirements_are_unambiguous"],
            exit_gates=["produced_artifacts"],
        ),
        TaskSpec(
            id="impl-schema",
            stage="implementation",
            description="Generate the API contract",
            agent="api_schema_generator",
            depends_on=["design-adr"],
            impact=Impact.HIGH,
            tags=["public_api"],
            exit_gates=["schema_is_valid"],
            retry=RetryPolicy(max_attempts=3, backoff_seconds=0.2),
            compensation_agent="artifact_compensator",
            params={"artifacts": ["openapi_schema"]},
        ),
        TaskSpec(
            id="impl-smoke",
            stage="implementation",
            description="End-to-end lifecycle smoke",
            agent="integration_smoke_agent",
            depends_on=["impl-schema"],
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
            exit_gates=["tests_pass"],
            retry=RetryPolicy(max_attempts=2, backoff_seconds=0.5),
            params={"test_path": "tests"},
        ),
        TaskSpec(
            id="verify-security",
            stage="testing",
            description="Static security review",
            agent="security_reviewer",
            depends_on=["impl-schema"],
            impact=Impact.MEDIUM,
            exit_gates=["no_critical_findings"],
            params={"source_root": "src/shortener"},
        ),
        TaskSpec(
            id="docs-api",
            stage="documentation",
            description="Generate the API reference",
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
            description="Assess release readiness once the clarified scope is verified",
            agent="release_manager",
            depends_on=["verify-tests", "verify-security", "docs-api", "impl-smoke"],
            impact=Impact.CRITICAL,
            exit_gates=["release_readiness_met", "produced_artifacts"],
        ),
    ]

    seed = {"mode": "ambiguous", "requirement": REQUIREMENT, "acceptance_criteria": []}
    return TaskGraph.from_specs("ambiguous", specs), seed

"""Requirements agents: intent extraction, ambiguity detection, decomposition."""

from __future__ import annotations

import os
import re

from ..types import Artifact, Impact, RetryPolicy, TaskResult, TaskSpec
from .base import AgentContext, BaseAgent, register

# Words that signal an under-specified requirement. Each maps to the question a
# reviewer would actually ask, so the output is actionable rather than a
# generic "this is vague".
_AMBIGUITY_MARKERS: dict[str, str] = {
    "fast": "What is the latency target (p50/p95) and at what request rate?",
    "scalable": "What throughput and data volume must this sustain, and over what horizon?",
    "secure": "Which threats are in scope, and what is the authentication model?",
    "safe": "What does 'safe' cover -- malicious targets, abuse, or content policy?",
    "reliable": "What availability target and recovery objectives apply?",
    "soon": "What is the hard deadline?",
    "some": "Which specific items are included?",
    "etc": "What is the complete list?",
    "user-friendly": "Which user journeys are being measured, and against what baseline?",
    "flexible": "Which dimensions must vary, and which may be fixed?",
    "better": "Better than what baseline, measured how?",
    "handle abuse": "What abuse classes, and what is the enforcement action?",
}

_MEASURABLE = re.compile(r"\b\d+\s*(ms|s|rps|qps|%|requests?|users?|days?|hours?)\b", re.I)


@register("requirements_analyst")
class RequirementsAnalyst(BaseAgent):
    """Normalise a raw requirement into an engineering problem statement.

    Emits ``open_questions`` onto the blackboard when the requirement is
    under-specified. The ``requirements_are_unambiguous`` entry gate reads that
    key, which is how a vague brief halts the pipeline instead of being guessed
    at downstream.
    """

    def execute(self, context: AgentContext) -> TaskResult:
        raw = context.param("requirement") or context.fact("requirement", "")
        if not raw:
            return TaskResult.failure(
                "no requirement supplied", "validation: missing 'requirement' parameter"
            )

        acceptance = list(context.param("acceptance_criteria", []))
        answers = context.fact("clarifications", {}) or {}

        open_questions: list[str] = []
        lowered = raw.lower()
        for marker, question in _AMBIGUITY_MARKERS.items():
            if marker in lowered and question not in answers:
                open_questions.append(question)

        if not acceptance and not _MEASURABLE.search(raw) and not answers:
            open_questions.append(
                "No measurable acceptance criteria were provided. What defines done?"
            )

        # Deduplicate while preserving the order a reviewer would read them in.
        open_questions = list(dict.fromkeys(open_questions))

        problem_statement = _render_problem_statement(raw, acceptance, answers, open_questions)
        path = _write(context, "requirements.md", problem_statement)

        decisions = [
            context.decision(
                summary="Normalised the raw requirement into a problem statement",
                rationale=(
                    "Downstream agents plan against a single normalised statement so that "
                    "design, tests and docs cannot drift from three different readings of "
                    "the same sentence."
                ),
                alternatives=[
                    "Pass the raw text to every agent (rejected: each re-interprets it)",
                    "Ask a human to rewrite it up front (rejected: defers all automation)",
                ],
            )
        ]
        if open_questions:
            decisions.append(
                context.decision(
                    summary=f"Flagged {len(open_questions)} ambiguity/ambiguities for a human",
                    rationale=(
                        "Guessing at an under-specified requirement produces confidently wrong "
                        "work. Halting here is cheaper than rolling back an implementation."
                    ),
                    alternatives=["Assume industry defaults and proceed (rejected: unauditable)"],
                    confidence=0.9,
                )
            )

        return TaskResult(
            ok=True,
            summary=(
                f"Normalised requirement; {len(open_questions)} open question(s), "
                f"{len(acceptance)} acceptance criterion/criteria"
            ),
            artifacts=[
                Artifact(
                    name="requirements",
                    kind="document",
                    path=path,
                    content=problem_statement,
                    metadata={"open_questions": len(open_questions)},
                )
            ],
            decisions=decisions,
            facts={
                "requirement": raw,
                "problem_statement": problem_statement,
                "open_questions": open_questions,
                "acceptance_criteria": acceptance,
            },
            metrics={"open_questions": float(len(open_questions))},
        )


@register("clarification_broker")
class ClarificationBroker(BaseAgent):
    """Resolve open questions, or safe-stop the run until a human answers.

    Answers may be pre-supplied via the ``clarifications`` seed fact (how a
    resumed run gets past this node). Absent answers, this agent does not
    invent them -- it requests a safe stop.
    """

    def execute(self, context: AgentContext) -> TaskResult:
        open_questions = list(context.fact("open_questions") or [])
        supplied = context.fact("clarifications", {}) or {}

        if not open_questions and not supplied:
            return TaskResult(
                ok=True,
                summary="no clarifications needed",
                facts={"open_questions": []},
            )

        # The analyst filters out questions it can already see answers for, so
        # `open_questions` may be empty while `supplied` is not. The answers
        # still have to be recorded and still drive re-planning -- returning
        # early here was the bug that made a resumed run skip its graft.
        if not open_questions:
            open_questions = list(supplied)

        unanswered = [question for question in open_questions if question not in supplied]

        if unanswered:
            body = "\n".join(f"- {question}" for question in unanswered)
            path = _write(context, "open-questions.md",
                          f"# Open questions\n\nThe run halted pending answers to:\n\n{body}\n")
            return TaskResult(
                ok=False,
                summary=f"{len(unanswered)} question(s) require a human answer",
                artifacts=[
                    Artifact(name="open_questions", kind="document", path=path,
                             content=body, metadata={"count": len(unanswered)})
                ],
                safe_stop_reason=(
                    f"{len(unanswered)} unanswered clarification(s); "
                    "re-run with --clarifications to resume"
                ),
                facts={"unanswered_questions": unanswered},
            )

        # All answered: record them, clear the gate, and graft in any extra
        # work the answers imply.
        resolved = "\n".join(f"**{q}**\n\n{supplied[q]}\n" for q in open_questions)
        path = _write(context, "clarifications.md", f"# Resolved clarifications\n\n{resolved}\n")

        requested = _derive_followup_nodes(context, supplied)

        return TaskResult(
            ok=True,
            summary=f"resolved {len(open_questions)} clarification(s) from operator input",
            artifacts=[
                Artifact(name="clarifications", kind="document", path=path, content=resolved)
            ],
            decisions=[
                context.decision(
                    summary="Adopted operator answers as binding scope",
                    rationale=(
                        "The answers are recorded as an artifact so that later disagreement "
                        "about scope is resolvable against a dated document rather than memory."
                    ),
                    derived_from=["requirements"],
                )
            ],
            facts={"open_questions": [], "resolved_clarifications": supplied},
            requested_nodes=requested,
            metrics={"clarifications_resolved": float(len(open_questions))},
        )


def _derive_followup_nodes(context: AgentContext, answers: dict) -> list[TaskSpec]:
    """Turn clarification answers into concrete extra graph nodes.

    This is the dynamic re-planning trigger: the original plan could not have
    contained a "malicious-URL screening" node, because nobody knew that was
    what "safe" meant until a human said so.
    """
    blob = " ".join(str(value).lower() for value in answers.values())
    specs: list[TaskSpec] = []
    if any(word in blob for word in ("malicious", "phishing", "malware", "blocklist")):
        specs.append(
            TaskSpec(
                id="impl-url-screening",
                stage="implementation",
                description="Verify malicious-target screening controls exist and are enforced",
                agent="security_control_verifier",
                impact=Impact.HIGH,
                tags=["public_api"],
                retry=RetryPolicy(max_attempts=2, backoff_seconds=0.1),
                exit_gates=["produced_artifacts"],
                params={"control": "malicious_url_screening"},
            )
        )
    if any(word in blob for word in ("rate limit", "abuse", "throttle", "quota")):
        specs.append(
            TaskSpec(
                id="impl-abuse-controls",
                stage="implementation",
                description="Verify abuse controls (rate limiting) exist and are enforced",
                agent="security_control_verifier",
                impact=Impact.MEDIUM,
                retry=RetryPolicy(max_attempts=2, backoff_seconds=0.1),
                exit_gates=["produced_artifacts"],
                params={"control": "rate_limiting"},
            )
        )
    return specs


@register("task_decomposer")
class TaskDecomposer(BaseAgent):
    """Produce the explicit work breakdown with dependencies and sequencing."""

    def execute(self, context: AgentContext) -> TaskResult:
        statement = context.fact("problem_statement", "")
        if not statement:
            return TaskResult.failure(
                "nothing to decompose", "validation: problem_statement missing"
            )

        mode = context.fact("mode", "greenfield")
        tasks = _breakdown_for(mode, context)
        lines = ["# Work breakdown", "", f"Mode: **{mode}**", ""]
        lines.append("| # | Task | Depends on | Exit criterion |")
        lines.append("|---|------|-----------|----------------|")
        for index, task in enumerate(tasks, start=1):
            lines.append(
                f"| {index} | {task['task']} | {task['depends_on'] or '-'} | {task['exit']} |"
            )
        body = "\n".join(lines) + "\n"
        path = _write(context, "work-breakdown.md", body)

        return TaskResult(
            ok=True,
            summary=f"decomposed into {len(tasks)} tasks",
            artifacts=[
                Artifact(name="work_breakdown", kind="document", path=path, content=body,
                         metadata={"task_count": len(tasks)})
            ],
            decisions=[
                context.decision(
                    summary="Sequenced tasks by dependency, not by stage order",
                    rationale=(
                        "Testing and documentation depend on the generated schema, not on each "
                        "other, so they are siblings that run in parallel and join at release. "
                        "Ordering by stage would have serialised them for no reason."
                    ),
                    derived_from=["requirements"],
                    alternatives=["Strict waterfall ordering (rejected: needlessly serial)"],
                )
            ],
            facts={"work_breakdown": tasks},
            metrics={"task_count": float(len(tasks))},
        )


def _breakdown_for(mode: str, context: AgentContext) -> list[dict]:
    common = [
        {"task": "Record architecture decisions (ADRs)", "depends_on": "requirements",
         "exit": "ADR artifact present"},
        {"task": "Generate the OpenAPI contract from the live app",
         "depends_on": "design", "exit": "schema has >= 1 path"},
        {"task": "Execute the automated test suite", "depends_on": "implementation",
         "exit": "zero failures, >0 tests"},
        {"task": "Static security review", "depends_on": "implementation",
         "exit": "no high/critical findings"},
        {"task": "Generate API reference documentation", "depends_on": "schema",
         "exit": "every endpoint documented"},
        {"task": "Assess release readiness", "depends_on": "tests, security, docs",
         "exit": "all release criteria met"},
    ]
    if mode == "brownfield":
        return [
            {"task": "Map impacted modules via import-graph analysis",
             "depends_on": "requirements", "exit": "impact map non-empty"},
            {"task": "Capture a regression baseline before any change",
             "depends_on": "impact analysis", "exit": "baseline recorded"},
        ] + common
    if mode == "ambiguous":
        return [
            {"task": "Resolve open questions with a human",
             "depends_on": "requirements", "exit": "zero open questions"},
        ] + common
    return common


def _render_problem_statement(
    raw: str, acceptance: list[str], answers: dict, open_questions: list[str]
) -> str:
    sections = [
        "# Normalised requirement",
        "",
        "## Raw input",
        "",
        f"> {raw}",
        "",
        "## Interpreted intent",
        "",
        _interpret(raw),
        "",
        "## Acceptance criteria",
        "",
    ]
    if acceptance:
        sections.extend(f"- [ ] {item}" for item in acceptance)
    else:
        sections.append("_None supplied by the requester._")
    sections += ["", "## Resolved clarifications", ""]
    if answers:
        sections.extend(f"- **{question}** {answer}" for question, answer in answers.items())
    else:
        sections.append("_None._")
    sections += ["", "## Open questions", ""]
    if open_questions:
        sections.extend(f"- {question}" for question in open_questions)
    else:
        sections.append("_None -- the requirement is actionable as written._")
    sections += [
        "",
        "## Out of scope",
        "",
        "- Anything not derivable from the statement above. Scope creep must re-enter",
        "  through the requirements stage so that it is gated and audited like any",
        "  other change.",
        "",
    ]
    return "\n".join(sections)


def _interpret(raw: str) -> str:
    lowered = raw.lower()
    facets = []
    if "shorten" in lowered or "short link" in lowered or "url" in lowered:
        facets.append(
            "Provide an HTTP API that maps a long target URL to a short, unguessable code "
            "and redirects on lookup."
        )
    if "analytic" in lowered or "click" in lowered or "stats" in lowered:
        facets.append(
            "Record per-click telemetry and expose aggregated statistics per link."
        )
    if "expire" in lowered or "ttl" in lowered:
        facets.append("Support time-bounded links that stop resolving once expired.")
    if "alias" in lowered or "custom" in lowered:
        facets.append("Support caller-chosen aliases subject to a reserved-word policy.")
    if any(word in lowered for word in ("safe", "secure", "abuse", "malicious")):
        facets.append(
            "Constrain which targets may be shortened and how often callers may act."
        )
    if not facets:
        facets.append("Requirement did not match a known capability family; treat as bespoke.")
    return "\n".join(f"{index}. {facet}" for index, facet in enumerate(facets, start=1))


def _write(context: AgentContext, filename: str, body: str) -> str:
    directory = os.path.join(context.output_dir, "artifacts")
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, filename)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(body)
    return path

"""Documentation, release-readiness, and compensation agents."""

from __future__ import annotations

import json
import os

from ..types import Artifact, TaskResult
from .base import AgentContext, BaseAgent, register


def _write(context: AgentContext, filename: str, body: str) -> str:
    directory = os.path.join(context.output_dir, "artifacts")
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, filename)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(body)
    return path


@register("documentation_writer")
class DocumentationWriter(BaseAgent):
    """Generate the API reference from the schema artifact.

    Coverage is computed by comparing documented operations against the schema,
    so the ``docs_cover_public_api`` gate fails on drift rather than on a
    subjective judgement about doc quality.
    """

    def execute(self, context: AgentContext) -> TaskResult:
        schema_artifact = context.artifact("openapi_schema")
        if schema_artifact is None or not schema_artifact.content:
            return TaskResult.failure(
                "no OpenAPI schema to document",
                "validation: openapi_schema artifact missing",
            )

        schema = json.loads(schema_artifact.content)
        paths = schema.get("paths", {})

        sections = [
            f"# {schema['info']['title']} — API reference",
            "",
            f"Version `{schema['info']['version']}`. Generated from the live OpenAPI",
            "document by the `documentation_writer` agent; do not edit by hand.",
            "",
            "## Endpoints",
            "",
        ]

        documented = 0
        total = 0
        for path in sorted(paths):
            for method in sorted(paths[path]):
                if method not in {"get", "post", "put", "patch", "delete"}:
                    continue
                total += 1
                operation = paths[path][method]
                summary = operation.get("summary") or operation.get("operationId") or ""
                if not summary:
                    continue
                documented += 1
                sections += [
                    f"### `{method.upper()} {path}`",
                    "",
                    summary + ".",
                    "",
                ]
                parameters = operation.get("parameters") or []
                if parameters:
                    sections += ["| Parameter | In | Required | Description |",
                                 "|-----------|----|----------|-------------|"]
                    for parameter in parameters:
                        sections.append(
                            f"| `{parameter['name']}` | {parameter['in']} | "
                            f"{'yes' if parameter.get('required') else 'no'} | "
                            f"{parameter.get('description', '')} |"
                        )
                    sections.append("")
                responses = operation.get("responses") or {}
                sections.append("Responses: " + ", ".join(
                    f"`{status}` {details.get('description', '')}".strip()
                    for status, details in sorted(responses.items())
                ))
                sections.append("")

        sections += _usage_examples()
        body = "\n".join(sections)
        path = _write(context, "api-reference.md", body)
        undocumented = total - documented

        return TaskResult(
            ok=True,
            summary=f"documented {documented}/{total} operations",
            artifacts=[
                Artifact(name="api_reference", kind="document", path=path, content=body,
                         metadata={"documented": documented, "total": total})
            ],
            decisions=[
                context.decision(
                    summary="Derive documentation from the schema artifact, not the source",
                    rationale=(
                        "Documenting from the schema means docs and contract share one "
                        "upstream. When the schema node re-runs and its fingerprint "
                        "changes, the re-planner invalidates this node automatically."
                    ),
                    derived_from=["openapi_schema"],
                )
            ],
            facts={"documented_operations": documented},
            metrics={
                "documented_endpoints": float(documented),
                "undocumented_endpoints": float(undocumented),
            },
        )


def _usage_examples() -> list[str]:
    return [
        "## Worked example",
        "",
        "```bash",
        "# Create",
        "curl -sS -X POST http://localhost:8000/api/v1/links \\",
        "  -H 'Content-Type: application/json' \\",
        "  -H 'Idempotency-Key: 9f2c1e' \\",
        "  -d '{\"target_url\": \"https://example.com/a/very/long/path\", \"ttl_seconds\": 3600}'",
        "",
        "# Follow (302)",
        "curl -sS -i http://localhost:8000/<code>",
        "",
        "# Statistics",
        "curl -sS http://localhost:8000/api/v1/links/<code>/stats | jq",
        "",
        "# Delete (subsequent follows return 410)",
        "curl -sS -X DELETE -i http://localhost:8000/api/v1/links/<code>",
        "```",
        "",
        "## Error model",
        "",
        "Every error shares one envelope:",
        "",
        "```json",
        '{"error": {"code": "unsafe_url", "message": "...", "details": {}}}',
        "```",
        "",
        "| Status | `code` | Meaning |",
        "|--------|--------|---------|",
        "| 409 | `alias_unavailable` | The requested alias is taken or reserved. |",
        "| 409 | `idempotency_conflict` | Key replayed with a different body. |",
        "| 410 | `link_gone` | The link existed and is now expired or deleted. |",
        "| 422 | `unsafe_url` | The target failed a security guardrail. |",
        "| 429 | `rate_limited` | Token bucket exhausted; see `Retry-After`. |",
        "| 503 | `code_allocation_failed` | Keyspace saturated; widen `code_length`. |",
        "",
    ]


@register("release_manager")
class ReleaseManager(BaseAgent):
    """Assess release readiness against evidence already on the blackboard.

    Deliberately has no authority to *perform* a release. It assembles the
    evidence and states whether the criteria are met; shipping stays a human
    action behind a CRITICAL-impact approval.
    """

    CRITERIA = [
        ("automated tests green", lambda ctx: (ctx.fact("test_counts") or {}).get("failed", 1) == 0
         and (ctx.fact("test_counts") or {}).get("passed", 0) > 0),
        ("no high or critical security findings",
         lambda ctx: (ctx.fact("security_blocking") or 0) == 0),
        ("API contract generated", lambda ctx: bool(ctx.fact("openapi_paths"))),
        ("API reference published", lambda ctx: ctx.artifact("api_reference") is not None),
        ("service verified runnable end-to-end",
         lambda ctx: ctx.fact("service_runnable") is True),
        ("no unresolved clarifications", lambda ctx: not (ctx.fact("open_questions") or [])),
        ("architecture decisions recorded",
         lambda ctx: ctx.artifact("architecture_decision_records") is not None),
    ]

    def execute(self, context: AgentContext) -> TaskResult:
        met: list[str] = []
        unmet: list[str] = []
        for label, predicate in self.CRITERIA:
            try:
                (met if predicate(context) else unmet).append(label)
            except Exception:  # noqa: BLE001 - a broken predicate is an unmet criterion
                unmet.append(label)

        body = _render_release(context, met, unmet)
        path = _write(context, "release-readiness.md", body)

        return TaskResult(
            ok=True,  # Reporting always succeeds; the gate blocks on `unmet`.
            summary=f"{len(met)}/{len(self.CRITERIA)} release criteria met",
            artifacts=[
                Artifact(name="release_readiness", kind="report", path=path, content=body,
                         metadata={"met": len(met), "unmet": len(unmet)})
            ],
            decisions=[
                context.decision(
                    summary="Agents assess readiness; humans perform the release",
                    rationale=(
                        "Shipping is irreversible from the customer's point of view. The "
                        "autonomy boundary is drawn here on purpose: the orchestrator can "
                        "prove a build is releasable, but not release it."
                    ),
                    derived_from=["test_report", "security_review", "api_reference"],
                )
            ],
            facts={"unmet_release_criteria": unmet, "release_ready": not unmet},
            metrics={"criteria_met": float(len(met)), "criteria_unmet": float(len(unmet))},
        )


def _render_release(context: AgentContext, met: list[str], unmet: list[str]) -> str:
    counts = context.fact("test_counts") or {}
    lines = [
        "# Release readiness",
        "",
        f"**Verdict: {'READY' if not unmet else 'NOT READY'}**",
        "",
        "## Criteria",
        "",
        "| Criterion | Status |",
        "|-----------|--------|",
    ]
    for label in met:
        lines.append(f"| {label} | met |")
    for label in unmet:
        lines.append(f"| {label} | **UNMET** |")
    lines += [
        "",
        "## Evidence",
        "",
        f"- tests: {counts.get('passed', 0)} passed, {counts.get('failed', 0)} failed",
        f"- security: {context.fact('security_blocking', 0)} blocking finding(s)",
        f"- API operations: {context.fact('openapi_operations', 0)}",
        f"- smoke checks: "
        f"{sum(1 for c in (context.fact('smoke_checks') or []) if c.get('passed'))} passed",
        "",
        "## Residual risk accepted by this release",
        "",
        "- DNS-rebinding SSRF is not mitigated in-process (ADR-005); requires egress filtering.",
        "- The rate limiter is per-process and does not hold across replicas.",
        "- Unique-visitor counts are approximate under NAT by design (ADR-004).",
        "",
        "Shipping requires a human approval at CRITICAL impact. This document is the",
        "evidence package for that decision, not the decision itself.",
        "",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Compensations
# --------------------------------------------------------------------------


@register("artifact_compensator")
class ArtifactCompensator(BaseAgent):
    """Undo a node's file side effects during rollback.

    Deletes only files this run generated, under the run's own output
    directory. A compensation that could reach outside its run would be a
    worse hazard than the failure it is cleaning up after.
    """

    def execute(self, context: AgentContext) -> TaskResult:
        targets = context.param("artifacts", [])
        output_root = os.path.abspath(os.path.join(context.output_dir, "artifacts"))
        removed: list[str] = []
        refused: list[str] = []

        for name in targets:
            artifact = context.artifact(name)
            if artifact is None or not artifact.path:
                continue
            resolved = os.path.abspath(artifact.path)
            if not resolved.startswith(output_root + os.sep):
                refused.append(resolved)
                continue
            if os.path.exists(resolved):
                os.remove(resolved)
                removed.append(os.path.relpath(resolved, output_root))

        summary = f"rolled back {len(removed)} artifact file(s)"
        if refused:
            summary += f"; refused {len(refused)} path(s) outside the run directory"
        return TaskResult(
            ok=not refused,
            summary=summary,
            error=None if not refused else "compensation target outside the run directory",
            facts={"rolled_back_artifacts": removed},
            metrics={"artifacts_removed": float(len(removed))},
        )


@register("noop_agent")
class NoopAgent(BaseAgent):
    """Succeeds and records why nothing was done. Used as a declared fallback."""

    def execute(self, context: AgentContext) -> TaskResult:
        reason = context.param("reason", "no action required")
        return TaskResult(
            ok=True,
            summary=f"no-op: {reason}",
            artifacts=[
                Artifact(name=f"noop_{context.spec.id}", kind="report",
                         content=f"No action taken for {context.spec.id}: {reason}")
            ],
            facts={f"noop_{context.spec.id}": reason},
        )

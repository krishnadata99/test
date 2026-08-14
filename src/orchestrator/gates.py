"""Entry and exit gates.

A gate is a named predicate evaluated by the engine, never by the agent. That
separation is the point: an agent cannot mark its own homework. Entry gates
decide whether a node should run at all; exit gates decide whether its output
is good enough to unblock downstream work.

Gates are registered by name so a graph definition stays declarative and
serialisable.
"""

from __future__ import annotations

from typing import Callable

from .types import GateContext, GateVerdict

GateFn = Callable[[GateContext], GateVerdict]

_REGISTRY: dict[str, GateFn] = {}


def gate(name: str) -> Callable[[GateFn], GateFn]:
    def decorator(function: GateFn) -> GateFn:
        if name in _REGISTRY:
            raise ValueError(f"gate {name!r} is already registered")
        _REGISTRY[name] = function
        return function

    return decorator


def get_gate(name: str) -> GateFn:
    try:
        return _REGISTRY[name]
    except KeyError as exc:
        raise KeyError(f"unknown gate {name!r}; registered: {sorted(_REGISTRY)}") from exc


def registered_gates() -> list[str]:
    return sorted(_REGISTRY)


# --------------------------------------------------------------------------
# Entry gates
# --------------------------------------------------------------------------


@gate("requirements_are_unambiguous")
def requirements_are_unambiguous(context: GateContext) -> GateVerdict:
    """Block design work while open clarifications remain.

    This is the gate that gives the ambiguous scenario its shape: rather than
    guessing, the run stops here and waits for a human answer.
    """
    open_questions = context.blackboard.get("open_questions") or []
    if open_questions:
        return GateVerdict.block(
            f"{len(open_questions)} unresolved clarification(s): "
            + "; ".join(str(question) for question in open_questions[:3])
        )
    return GateVerdict.ok("no open clarifications")


@gate("has_impact_analysis")
def has_impact_analysis(context: GateContext) -> GateVerdict:
    """Brownfield only: refuse to modify code we have not mapped."""
    impacted = context.blackboard.get("impacted_modules")
    if not impacted:
        return GateVerdict.block("no impact analysis on the blackboard")
    return GateVerdict.ok(f"{len(impacted)} impacted module(s) identified")


@gate("is_brownfield")
def is_brownfield(context: GateContext) -> GateVerdict:
    """Not-applicable rather than failure when the run is greenfield."""
    if context.blackboard.get("mode") == "brownfield":
        return GateVerdict.ok("brownfield run")
    return GateVerdict.not_applicable("run is not brownfield; nothing to analyse")


@gate("design_approved")
def design_approved(context: GateContext) -> GateVerdict:
    if "architecture_decision_records" not in context.artifacts:
        return GateVerdict.block("no ADRs produced by the design stage")
    return GateVerdict.ok("ADRs present")


# --------------------------------------------------------------------------
# Exit gates
# --------------------------------------------------------------------------


@gate("produced_artifacts")
def produced_artifacts(context: GateContext) -> GateVerdict:
    if context.result is None or not context.result.artifacts:
        return GateVerdict.block("node produced no artifacts")
    return GateVerdict.ok(f"{len(context.result.artifacts)} artifact(s)")


@gate("tests_pass")
def tests_pass(context: GateContext) -> GateVerdict:
    """Hard quality gate: a real pytest run must have zero failures."""
    result = context.result
    if result is None:
        return GateVerdict.block("no test result")
    failed = int(result.metrics.get("tests_failed", -1))
    passed = int(result.metrics.get("tests_passed", 0))
    if failed < 0:
        return GateVerdict.block("test agent did not report a failure count")
    if failed > 0:
        return GateVerdict.block(f"{failed} test(s) failing")
    if passed == 0:
        return GateVerdict.block("zero tests executed -- treating as a failure, not a pass")
    return GateVerdict.ok(f"{passed} test(s) passing")


@gate("no_critical_findings")
def no_critical_findings(context: GateContext) -> GateVerdict:
    """Security review gate. High/critical findings stop the pipeline."""
    result = context.result
    if result is None:
        return GateVerdict.block("no security result")
    critical = int(result.metrics.get("critical_findings", 0))
    high = int(result.metrics.get("high_findings", 0))
    if critical or high:
        return GateVerdict.block(f"{critical} critical and {high} high finding(s)")
    return GateVerdict.ok("no high or critical findings")


@gate("schema_is_valid")
def schema_is_valid(context: GateContext) -> GateVerdict:
    result = context.result
    if result is None or not result.metrics.get("openapi_paths"):
        return GateVerdict.block("no OpenAPI paths generated")
    return GateVerdict.ok(f"{int(result.metrics['openapi_paths'])} path(s) in the schema")


@gate("docs_cover_public_api")
def docs_cover_public_api(context: GateContext) -> GateVerdict:
    """Documentation must not drift from the generated schema."""
    result = context.result
    if result is None:
        return GateVerdict.block("no documentation result")
    undocumented = int(result.metrics.get("undocumented_endpoints", 0))
    if undocumented:
        return GateVerdict.block(f"{undocumented} endpoint(s) undocumented")
    return GateVerdict.ok("all endpoints documented")


@gate("release_readiness_met")
def release_readiness_met(context: GateContext) -> GateVerdict:
    result = context.result
    if result is None:
        return GateVerdict.block("no release result")
    unmet = result.facts.get("unmet_release_criteria") or []
    if unmet:
        return GateVerdict.block("unmet criteria: " + ", ".join(unmet))
    return GateVerdict.ok("all release criteria met")

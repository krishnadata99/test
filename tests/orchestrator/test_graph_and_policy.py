"""Unit tests for the graph, policy engine, retry policy and re-planner."""

from __future__ import annotations

import pytest

from orchestrator.graph import GraphError, TaskGraph
from orchestrator.policy import Effect, PolicyContext, PolicyEngine
from orchestrator.replan import Replanner
from orchestrator.state import RunState
from orchestrator.types import (
    Artifact,
    Autonomy,
    Impact,
    NodeStatus,
    RetryPolicy,
    TaskResult,
    TaskSpec,
)


def spec(node_id, depends_on=None, **kwargs) -> TaskSpec:
    return TaskSpec(
        id=node_id,
        stage=kwargs.pop("stage", "implementation"),
        description=kwargs.pop("description", node_id),
        agent=kwargs.pop("agent", "noop_agent"),
        depends_on=depends_on or [],
        **kwargs,
    )


# -- graph -----------------------------------------------------------------


def test_layers_group_parallelisable_nodes():
    graph = TaskGraph.from_specs("g", [
        spec("a"), spec("b", ["a"]), spec("c", ["a"]), spec("d", ["b", "c"]),
    ])
    assert graph.topological_layers() == [["a"], ["b", "c"], ["d"]]


def test_cycles_are_rejected():
    graph = TaskGraph.from_specs("g", [spec("a"), spec("b", ["a"])])
    with pytest.raises(GraphError, match="cycle"):
        graph.add_dependency("a", "b")
    # The rejected edge must not have been left behind.
    assert graph.nodes["a"].depends_on == []


def test_self_dependency_is_rejected():
    with pytest.raises(GraphError, match="itself"):
        TaskGraph.from_specs("g", [spec("a", ["a"])])


def test_dangling_dependency_is_rejected():
    with pytest.raises(GraphError, match="unknown node"):
        TaskGraph.from_specs("g", [spec("a", ["ghost"])])


def test_duplicate_node_id_is_rejected():
    graph = TaskGraph.from_specs("g", [spec("a")])
    with pytest.raises(GraphError, match="duplicate"):
        graph.add_node(spec("a"))


def test_transitive_dependents():
    graph = TaskGraph.from_specs("g", [
        spec("a"), spec("b", ["a"]), spec("c", ["b"]), spec("z"),
    ])
    assert graph.transitive_dependents("a") == {"b", "c"}
    assert graph.transitive_dependents("z") == set()


def test_roots_and_leaves():
    graph = TaskGraph.from_specs("g", [spec("a"), spec("b", ["a"])])
    assert graph.roots() == ["a"] and graph.leaves() == ["b"]


def test_mermaid_render_includes_every_edge():
    graph = TaskGraph.from_specs("g", [spec("a"), spec("b", ["a"])])
    assert "a --> b" in graph.to_mermaid()


# -- retry policy ----------------------------------------------------------


def test_non_retryable_errors_are_classified():
    policy = RetryPolicy(max_attempts=3)
    assert policy.is_retryable("connection reset") is True
    assert policy.is_retryable("validation: missing field") is False
    assert policy.is_retryable("policy_denied: nope") is False


def test_backoff_is_exponential():
    policy = RetryPolicy(backoff_seconds=1.0, backoff_multiplier=2.0)
    assert [policy.delay_for(n) for n in (1, 2, 3)] == [1.0, 2.0, 4.0]


# -- policy engine ---------------------------------------------------------


def context(node_spec, autonomy=Autonomy.SUPERVISED, phase="pre", result=None, blackboard=None):
    return PolicyContext(
        spec=node_spec, autonomy=autonomy,
        blackboard=blackboard if blackboard is not None else {"artifact_names": []},
        result=result, phase=phase,
    )


@pytest.mark.parametrize(
    "autonomy,impact,expected",
    [
        (Autonomy.MANUAL, Impact.LOW, Effect.REQUIRE_APPROVAL),
        (Autonomy.SUPERVISED, Impact.LOW, Effect.ALLOW),
        (Autonomy.SUPERVISED, Impact.HIGH, Effect.REQUIRE_APPROVAL),
        (Autonomy.AUTONOMOUS, Impact.HIGH, Effect.ALLOW),
        (Autonomy.AUTONOMOUS, Impact.CRITICAL, Effect.REQUIRE_APPROVAL),
        (Autonomy.UNATTENDED, Impact.CRITICAL, Effect.DENY),
    ],
)
def test_autonomy_thresholds(autonomy, impact, expected):
    engine = PolicyEngine()
    decision, _ = engine.evaluate(context(spec("n", impact=impact), autonomy=autonomy))
    assert decision.effect is expected


def test_public_api_tag_forces_approval_even_when_autonomous():
    engine = PolicyEngine()
    decision, _ = engine.evaluate(
        context(spec("n", impact=Impact.LOW, tags=["public_api"]),
                autonomy=Autonomy.AUTONOMOUS)
    )
    assert decision.effect is Effect.REQUIRE_APPROVAL


def test_deny_beats_approval():
    """A single DENY must win over any number of softer verdicts."""
    engine = PolicyEngine()
    node = spec("n", impact=Impact.CRITICAL, tags=["public_api", "destructive"])
    decision, fired = engine.evaluate(context(node, autonomy=Autonomy.UNATTENDED))
    assert decision.effect is Effect.DENY
    assert len(fired) > 1


def test_destructive_with_compensation_requires_approval_not_denial():
    engine = PolicyEngine()
    node = spec("n", tags=["destructive", "reversible"])
    decision, _ = engine.evaluate(context(node))
    assert decision.effect is Effect.REQUIRE_APPROVAL


def test_secret_in_artifact_is_denied():
    engine = PolicyEngine()
    result = TaskResult(
        ok=True, summary="",
        artifacts=[Artifact(name="a", kind="document",
                            content="token = ghp_" + "A" * 30)],
    )
    decision, _ = engine.evaluate(context(spec("n"), phase="post", result=result))
    assert decision.effect is Effect.DENY
    assert decision.rule == "security.no_secrets_in_artifacts"


def test_raw_pii_design_is_denied():
    engine = PolicyEngine()
    result = TaskResult(ok=True, summary="", facts={"stores_raw_pii": True})
    decision, _ = engine.evaluate(context(spec("n"), phase="post", result=result))
    assert decision.rule == "compliance.pii_minimisation"


def test_release_without_evidence_is_denied():
    engine = PolicyEngine()
    node = spec("rel", stage="release", impact=Impact.LOW)
    decision, _ = engine.evaluate(context(node, blackboard={"artifact_names": []}))
    assert decision.effect is Effect.DENY


def test_release_with_evidence_is_permitted():
    engine = PolicyEngine()
    node = spec("rel", stage="release", impact=Impact.LOW)
    decision, _ = engine.evaluate(
        context(node, blackboard={"artifact_names": ["test_report", "security_review"]})
    )
    assert decision.effect is Effect.ALLOW


# -- re-planner ------------------------------------------------------------


def test_graft_adds_a_node_and_rewires_downstream():
    graph = TaskGraph.from_specs("g", [spec("a"), spec("b", ["a"])])
    state = RunState("run-1", "g", ".")
    outcome = Replanner(graph, state).graft("a", [spec("new")])

    assert outcome.added == ["new"]
    assert "a" in graph.nodes["new"].depends_on          # implicit dependency
    assert "new" in graph.nodes["b"].depends_on          # downstream rewired


def test_graft_rejects_a_duplicate_id():
    graph = TaskGraph.from_specs("g", [spec("a")])
    outcome = Replanner(graph, RunState("r", "g", ".")).graft("a", [spec("a")])
    assert outcome.added == [] and outcome.rejected


def test_upstream_drift_invalidates_stale_downstream_only():
    graph = TaskGraph.from_specs("g", [spec("a"), spec("b", ["a"]), spec("c", ["a"])])
    state = RunState("r", "g", ".")

    state.absorb("a", TaskResult(ok=True, summary="", artifacts=[
        Artifact("doc", "document", content="v1"),
        Artifact("stable", "document", content="unchanged"),
    ]))
    doc_v1 = state.artifacts["doc"].fingerprint
    stable = state.artifacts["stable"].fingerprint

    # b consumed the document that is about to change; c consumed only the one
    # that does not, so c must survive the invalidation sweep.
    for node_id, fingerprints in (("b", {"doc": doc_v1}), ("c", {"stable": stable})):
        record = state.record(node_id)
        record.status = NodeStatus.SUCCEEDED
        record.input_fingerprints = fingerprints

    state.absorb("a", TaskResult(ok=True, summary="",
                                 artifacts=[Artifact("doc", "document", content="v2")]))
    outcome = Replanner(graph, state).invalidate("a")

    assert outcome.invalidated == ["b"]
    assert state.status_of("b") is NodeStatus.INVALIDATED
    assert state.status_of("c") is NodeStatus.SUCCEEDED


# -- state -----------------------------------------------------------------


def test_blackboard_records_provenance():
    state = RunState("r", "s", ".")
    state.put_facts("node-a", {"key": "value"})
    assert state.fact("key") == "value"
    assert state.provenance()["key"]["written_by"] == "node-a"


def test_checkpoint_is_written_atomically(tmp_path):
    state = RunState("r", "s", ".")
    state.put_facts("n", {"a": 1})
    path = state.checkpoint(str(tmp_path))
    assert not list(tmp_path.glob("*.tmp"))

    import json
    with open(path, encoding="utf-8") as handle:
        assert json.load(handle)["blackboard"]["a"] == 1


def test_concurrent_checkpoints_do_not_race(tmp_path):
    """Regression: a shared temp filename let one writer replace another's
    half-written file, surfacing as a spurious node failure under parallelism."""
    import json
    import threading

    state = RunState("r", "s", ".")
    state.put_facts("n", {"a": 1})
    errors: list[Exception] = []

    def write() -> None:
        try:
            for _ in range(20):
                state.checkpoint(str(tmp_path))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=write) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors, errors
    assert not list(tmp_path.glob("*.tmp"))
    with open(tmp_path / "state.json", encoding="utf-8") as handle:
        assert json.load(handle)["run_id"] == "r"


def test_artifact_fingerprint_is_content_addressed():
    first = Artifact("a", "document", content="same")
    second = Artifact("a", "document", content="same")
    third = Artifact("a", "document", content="different")
    assert first.fingerprint == second.fingerprint != third.fingerprint

"""Engine behaviour tests.

These use purpose-built fake agents rather than the real SDLC agents, so each
test isolates one engine behaviour: retry, fallback, rollback, gating,
approval, parallelism, safe-stop, failure propagation.
"""

from __future__ import annotations

import threading
import time

import pytest

from orchestrator.agents.base import BaseAgent, _REGISTRY, register
from orchestrator.approvals import (
    ApprovalResponse,
    AutoApprovalBroker,
    HaltingApprovalBroker,
    PreseededApprovalBroker,
)
from orchestrator.engine import EngineConfig, Orchestrator
from orchestrator.graph import TaskGraph
from orchestrator.types import (
    Artifact,
    Autonomy,
    Impact,
    NodeStatus,
    RetryPolicy,
    RunStatus,
    TaskResult,
    TaskSpec,
)


# -- fake agents -----------------------------------------------------------

_STATE: dict = {}


@register("t_ok")
class OkAgent(BaseAgent):
    def execute(self, context):
        _STATE.setdefault("order", []).append(context.spec.id)
        return TaskResult(
            ok=True,
            summary=f"{context.spec.id} ok",
            artifacts=[Artifact(name=f"art_{context.spec.id}", kind="report",
                                content=context.param("content", "v1"))],
            facts={f"{context.spec.id}_done": True},
        )


@register("t_fail")
class FailAgent(BaseAgent):
    def execute(self, context):
        return TaskResult.failure("always fails", "transient upstream error")


@register("t_flaky")
class FlakyAgent(BaseAgent):
    """Fails until the configured attempt number, then succeeds."""

    def execute(self, context):
        succeed_on = context.param("succeed_on_attempt", 2)
        if context.attempt < succeed_on:
            return TaskResult.failure(f"attempt {context.attempt} failed", "transient error")
        return TaskResult(
            ok=True,
            summary=f"recovered on attempt {context.attempt}",
            artifacts=[Artifact(name=f"art_{context.spec.id}", kind="report", content="ok")],
        )


@register("t_nonretryable")
class NonRetryableAgent(BaseAgent):
    def execute(self, context):
        return TaskResult.failure("bad input", "validation: field is required")


@register("t_slow")
class SlowAgent(BaseAgent):
    def execute(self, context):
        barrier: threading.Barrier = _STATE["barrier"]
        try:
            barrier.wait(timeout=5)
        except threading.BrokenBarrierError:
            return TaskResult.failure("did not run concurrently", "no parallelism")
        return TaskResult(ok=True, summary="ran concurrently",
                          artifacts=[Artifact(f"art_{context.spec.id}", "report", content="x")])


@register("t_compensate")
class CompensateAgent(BaseAgent):
    def execute(self, context):
        _STATE.setdefault("compensated", []).append(context.spec.id)
        return TaskResult(ok=True, summary=f"compensated {context.spec.id}")


@register("t_safe_stop")
class SafeStopAgent(BaseAgent):
    def execute(self, context):
        return TaskResult(ok=False, summary="needs a human",
                          safe_stop_reason="human input required")


@register("t_grafter")
class GrafterAgent(BaseAgent):
    def execute(self, context):
        return TaskResult(
            ok=True,
            summary="requested extra work",
            artifacts=[Artifact(f"art_{context.spec.id}", "report", content="x")],
            requested_nodes=[
                TaskSpec(id="grafted", stage="implementation",
                         description="discovered work", agent="t_ok")
            ],
        )


@pytest.fixture(autouse=True)
def clean_state():
    _STATE.clear()
    yield
    _STATE.clear()


def spec(node_id, agent="t_ok", depends_on=None, **kwargs) -> TaskSpec:
    return TaskSpec(
        id=node_id,
        stage=kwargs.pop("stage", "implementation"),
        description=kwargs.pop("description", node_id),
        agent=agent,
        depends_on=depends_on or [],
        **kwargs,
    )


def build(specs, tmp_path, **config_kwargs) -> Orchestrator:
    broker = config_kwargs.pop("broker", None) or AutoApprovalBroker()
    config = EngineConfig(
        autonomy=config_kwargs.pop("autonomy", Autonomy.UNATTENDED),
        max_parallelism=config_kwargs.pop("max_parallelism", 4),
        output_dir=str(tmp_path),
        audit_path=str(tmp_path / "audit.jsonl"),
        echo=False,
        **config_kwargs,
    )
    return Orchestrator(TaskGraph.from_specs("test", specs), config=config, broker=broker)


# -- happy path ------------------------------------------------------------


def test_linear_run_succeeds(tmp_path):
    report = build([spec("a"), spec("b", depends_on=["a"])], tmp_path).run()
    assert report.status is RunStatus.SUCCEEDED
    assert _STATE["order"] == ["a", "b"]
    assert report.metrics["success_rate"] == 1.0


def test_artifacts_and_facts_reach_the_blackboard(tmp_path):
    report = build([spec("a")], tmp_path).run()
    assert "art_a" in report.state.artifacts
    assert report.state.fact("a_done") is True


def test_audit_log_is_written_and_ordered(tmp_path):
    report = build([spec("a")], tmp_path).run()
    seqs = [event["seq"] for event in report.audit]
    assert seqs == sorted(seqs)
    assert (tmp_path / "audit.jsonl").read_text().count("\n") == len(report.audit)


def test_checkpoint_is_written(tmp_path):
    build([spec("a")], tmp_path).run()
    assert (tmp_path / "state.json").exists()


# -- parallelism and synchronisation --------------------------------------


def test_siblings_execute_concurrently(tmp_path):
    """A barrier that only clears if both siblings are in flight at once."""
    _STATE["barrier"] = threading.Barrier(2)
    report = build(
        [spec("root"), spec("x", "t_slow", ["root"]), spec("y", "t_slow", ["root"])],
        tmp_path, max_parallelism=4,
    ).run()
    assert report.status is RunStatus.SUCCEEDED


def test_join_waits_for_every_upstream(tmp_path):
    report = build(
        [spec("a"), spec("b", depends_on=["a"]), spec("c", depends_on=["a"]),
         spec("d", depends_on=["b", "c"])],
        tmp_path, max_parallelism=1,
    ).run()
    order = _STATE["order"]
    assert order.index("d") > max(order.index("b"), order.index("c"))
    assert report.status is RunStatus.SUCCEEDED


# -- retries, fallback, non-retryable -------------------------------------


def test_retry_recovers_and_records_mttr(tmp_path):
    node = spec("flaky", "t_flaky", retry=RetryPolicy(max_attempts=3, backoff_seconds=0.01),
                params={"succeed_on_attempt": 3})
    report = build([node], tmp_path).run()
    assert report.status is RunStatus.SUCCEEDED
    assert report.state.nodes["flaky"].attempts == 3
    assert report.metrics["retry_count"] == 2
    assert report.metrics["mttr_seconds"] > 0
    assert report.metrics["recovered_nodes"] == 1


def test_exhausted_retries_fail_the_node(tmp_path):
    node = spec("f", "t_fail", retry=RetryPolicy(max_attempts=2, backoff_seconds=0.01))
    report = build([node], tmp_path).run()
    assert report.status is RunStatus.FAILED
    assert report.state.nodes["f"].attempts == 2


def test_non_retryable_errors_are_not_retried(tmp_path):
    node = spec("v", "t_nonretryable", retry=RetryPolicy(max_attempts=5, backoff_seconds=0.01))
    report = build([node], tmp_path).run()
    assert report.state.nodes["v"].attempts == 1
    assert any(event["event"] == "node.retry_skipped" for event in report.audit)


def test_fallback_agent_rescues_a_failing_node(tmp_path):
    node = spec("f", "t_fail", retry=RetryPolicy(max_attempts=1),
                fallback_agent="t_ok")
    report = build([node], tmp_path).run()
    assert report.status is RunStatus.SUCCEEDED
    assert report.state.nodes["f"].used_fallback is True
    assert report.metrics["fallback_count"] == 1


# -- failure propagation and rollback -------------------------------------


def test_failure_blocks_downstream_but_not_siblings(tmp_path):
    report = build(
        [spec("a"), spec("bad", "t_fail", ["a"], retry=RetryPolicy(max_attempts=1)),
         spec("downstream", depends_on=["bad"]), spec("sibling", depends_on=["a"])],
        tmp_path,
    ).run()
    assert report.state.nodes["downstream"].status is NodeStatus.BLOCKED
    assert report.state.nodes["sibling"].status is NodeStatus.SUCCEEDED
    assert report.status is RunStatus.FAILED


def test_rollback_runs_compensations(tmp_path):
    report = build(
        [spec("a", compensation_agent="t_compensate"),
         spec("bad", "t_fail", ["a"], retry=RetryPolicy(max_attempts=1),
              compensation_agent="t_compensate")],
        tmp_path,
    ).run()
    assert "bad" in _STATE["compensated"]
    assert report.metrics["rollback_count"] >= 1


def test_compensation_refuses_paths_outside_the_run_directory(tmp_path):
    """The rollback agent must never delete files it did not create."""
    from orchestrator.agents.base import AgentContext
    from orchestrator.agents.delivery import ArtifactCompensator

    outside = tmp_path / "precious.txt"
    outside.write_text("do not delete me")
    context = AgentContext(
        run_id="r",
        spec=spec("n", params={"artifacts": ["evil"]}),
        blackboard={},
        artifacts={"evil": Artifact("evil", "document", path=str(outside))},
        workspace=str(tmp_path),
        output_dir=str(tmp_path / "run"),
    )
    result = ArtifactCompensator().run(context)
    assert result.ok is False
    assert outside.exists()


# -- gates -----------------------------------------------------------------


def test_entry_gate_can_skip_a_node_without_failing_the_run(tmp_path):
    node = spec("bf", entry_gates=["is_brownfield"])
    report = build([node, spec("after", depends_on=["bf"])], tmp_path).run()
    assert report.state.nodes["bf"].status is NodeStatus.SKIPPED
    assert report.state.nodes["after"].status is NodeStatus.SUCCEEDED
    assert report.status is RunStatus.SUCCEEDED


def test_entry_gate_can_block(tmp_path):
    orchestrator = build([spec("n", entry_gates=["requirements_are_unambiguous"])], tmp_path)
    report = orchestrator.run(seed_facts={"open_questions": ["what does 'safe' mean?"]})
    assert report.state.nodes["n"].status is NodeStatus.BLOCKED
    assert report.status is RunStatus.FAILED


def test_exit_gate_failure_fails_the_node(tmp_path):
    @register("t_no_artifacts")
    class NoArtifacts(BaseAgent):
        def execute(self, context):
            return TaskResult(ok=True, summary="produced nothing")

    try:
        node = spec("n", "t_no_artifacts", exit_gates=["produced_artifacts"])
        report = build([node], tmp_path).run()
        assert report.state.nodes["n"].status is NodeStatus.FAILED
        assert any(e["event"] == "gate.fail" and e.get("kind") == "exit"
                   for e in report.audit)
    finally:
        _REGISTRY.pop("t_no_artifacts", None)


def test_zero_tests_is_treated_as_a_failure_not_a_pass():
    """A suite that ran nothing must not satisfy the tests_pass gate."""
    from orchestrator.gates import get_gate
    from orchestrator.types import GateContext

    verdict = get_gate("tests_pass")(
        GateContext(node_id="n", blackboard={}, artifacts={},
                    result=TaskResult(ok=True, summary="",
                                      metrics={"tests_passed": 0, "tests_failed": 0}))
    )
    assert verdict.passed is False


# -- policy and approvals --------------------------------------------------


def test_high_impact_node_requires_approval_when_supervised(tmp_path):
    report = build([spec("n", impact=Impact.HIGH)], tmp_path,
                   autonomy=Autonomy.SUPERVISED).run()
    assert report.metrics["approvals_requested"] == 1
    assert report.metrics["approvals_granted"] == 1
    assert report.status is RunStatus.SUCCEEDED


def test_denied_approval_blocks_the_node(tmp_path):
    class Denier:
        name = "denier"

        def request(self, request):
            return ApprovalResponse(approved=False, approver="reviewer", note="no")

    orchestrator = Orchestrator(
        TaskGraph.from_specs("test", [spec("n", impact=Impact.HIGH)]),
        config=EngineConfig(autonomy=Autonomy.SUPERVISED, output_dir=str(tmp_path),
                            echo=False),
        broker=Denier(),
    )
    report = orchestrator.run()
    assert report.state.nodes["n"].status is NodeStatus.BLOCKED
    assert report.status is RunStatus.FAILED


def test_deferred_approval_halts_the_run_with_a_checkpoint(tmp_path):
    orchestrator = Orchestrator(
        TaskGraph.from_specs("test", [spec("n", impact=Impact.HIGH), spec("m")]),
        config=EngineConfig(autonomy=Autonomy.SUPERVISED, output_dir=str(tmp_path),
                            echo=False, max_parallelism=1),
        broker=HaltingApprovalBroker(),
    )
    report = orchestrator.run()
    assert report.status is RunStatus.SAFE_STOPPED
    assert "awaiting human approval" in (report.stop_reason or "")
    assert (tmp_path / "state.json").exists()


def test_preseeded_approvals_unblock_a_halted_node(tmp_path):
    import json

    approvals = tmp_path / "approvals.json"
    approvals.write_text(json.dumps({"n": {"approved": True, "approver": "alice"}}))
    orchestrator = Orchestrator(
        TaskGraph.from_specs("test", [spec("n", impact=Impact.HIGH)]),
        config=EngineConfig(autonomy=Autonomy.SUPERVISED, output_dir=str(tmp_path),
                            echo=False),
        broker=PreseededApprovalBroker(str(approvals)),
    )
    report = orchestrator.run()
    assert report.status is RunStatus.SUCCEEDED
    assert report.state.pending_approvals[0]["response"]["approver"] == "alice"


def test_policy_denial_blocks_without_asking_anyone(tmp_path):
    report = build([spec("n", impact=Impact.CRITICAL)], tmp_path,
                   autonomy=Autonomy.UNATTENDED).run()
    assert report.metrics["policy_denials"] == 1
    assert report.metrics["approvals_requested"] == 0


# -- safe stop and re-planning --------------------------------------------


def test_agent_can_request_a_safe_stop(tmp_path):
    report = build([spec("n", "t_safe_stop"), spec("m", depends_on=["n"])],
                   tmp_path, max_parallelism=1).run()
    assert report.status is RunStatus.SAFE_STOPPED
    assert "human input required" in (report.stop_reason or "")


def test_grafted_node_is_executed_and_rewired(tmp_path):
    report = build([spec("a", "t_grafter"), spec("b", depends_on=["a"])],
                   tmp_path).run()
    assert "grafted" in report.state.nodes
    assert report.state.nodes["grafted"].status is NodeStatus.SUCCEEDED
    assert report.metrics["replans"] >= 1
    # b must have waited for the grafted work, not raced it.
    order = _STATE["order"]
    assert order.index("b") > order.index("grafted")


# -- reporting -------------------------------------------------------------


def test_metrics_summary_shape(tmp_path):
    report = build([spec("a"), spec("b", depends_on=["a"])], tmp_path).run()
    for key in ("success_rate", "retry_frequency", "rollback_frequency",
                "mttr_seconds", "end_to_end_seconds", "nodes_executed"):
        assert key in report.metrics


def test_report_serialises_to_json(tmp_path):
    import json

    report = build([spec("a")], tmp_path).run()
    assert json.loads(json.dumps(report.to_dict(), default=str))["status"] == "succeeded"


def test_decision_lineage_is_recorded(tmp_path):
    @register("t_decider")
    class Decider(BaseAgent):
        def execute(self, context):
            return TaskResult(
                ok=True, summary="decided",
                artifacts=[Artifact("art", "report", content="x")],
                decisions=[context.decision("chose X", "because Y",
                                            derived_from=["requirements"])],
            )

    try:
        report = build([spec("n", "t_decider")], tmp_path).run()
        decision = report.state.decisions[0]
        assert decision.node_id == "n"
        assert decision.derived_from == ["requirements"]
    finally:
        _REGISTRY.pop("t_decider", None)


def test_unknown_agent_fails_the_node_cleanly(tmp_path):
    report = build([spec("n", "does_not_exist", retry=RetryPolicy(max_attempts=1))],
                   tmp_path).run()
    assert report.state.nodes["n"].status is NodeStatus.FAILED
    assert "unsupported agent" in (report.state.nodes["n"].error or "")


def test_agent_exception_does_not_kill_the_run(tmp_path):
    @register("t_raises")
    class Raiser(BaseAgent):
        def execute(self, context):
            raise RuntimeError("boom")

    try:
        report = build(
            [spec("n", "t_raises", retry=RetryPolicy(max_attempts=1)), spec("ok")],
            tmp_path,
        ).run()
        assert report.state.nodes["n"].status is NodeStatus.FAILED
        assert report.state.nodes["ok"].status is NodeStatus.SUCCEEDED
    finally:
        _REGISTRY.pop("t_raises", None)

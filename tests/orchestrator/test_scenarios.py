"""End-to-end scenario tests.

These run the real orchestrator over the real repository, including agents that
shell out to pytest. They are skipped inside a child run (see
``AgentContext.run_command``) so the recursion terminates.
"""

from __future__ import annotations

import json
import os

import pytest

from orchestrator.approvals import AutoApprovalBroker, HaltingApprovalBroker
from orchestrator.engine import EngineConfig, Orchestrator
from orchestrator.scenarios import SCENARIOS
from orchestrator.types import Autonomy, NodeStatus, RunStatus

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(
        os.environ.get("ORCHESTRATOR_CHILD_RUN") == "1",
        reason="nested orchestration run; skipping to bound recursion",
    ),
]

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def run_scenario(name, tmp_path, *, seed_overrides=None, broker=None,
                 autonomy=Autonomy.SUPERVISED):
    graph, seed = SCENARIOS[name]()
    # Point the test-running nodes at the product suite only: running the whole
    # suite from inside the suite is what the child-run guard exists to bound,
    # and this keeps these tests fast as well as terminating.
    for node in graph.nodes.values():
        if "test_path" in node.params:
            node.params["test_path"] = "tests/shortener"
    seed.update(seed_overrides or {})
    orchestrator = Orchestrator(
        graph,
        config=EngineConfig(
            autonomy=autonomy,
            max_parallelism=4,
            workspace=REPO_ROOT,
            output_dir=str(tmp_path),
            audit_path=str(tmp_path / "audit.jsonl"),
            echo=False,
        ),
        broker=broker or AutoApprovalBroker(),
    )
    return orchestrator.run(seed_facts=seed)


# -- graph definitions -----------------------------------------------------


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_every_scenario_graph_is_acyclic(name):
    graph, _ = SCENARIOS[name]()
    graph.validate()
    assert graph.topological_layers()


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_every_referenced_agent_and_gate_exists(name):
    from orchestrator.agents import registered_agents
    from orchestrator.gates import registered_gates

    graph, _ = SCENARIOS[name]()
    agents, gates = set(registered_agents()), set(registered_gates())
    for spec in graph.nodes.values():
        assert spec.agent in agents, f"{spec.id} -> unknown agent {spec.agent}"
        for gate in spec.entry_gates + spec.exit_gates:
            assert gate in gates, f"{spec.id} -> unknown gate {gate}"
        if spec.fallback_agent:
            assert spec.fallback_agent in agents
        if spec.compensation_agent:
            assert spec.compensation_agent in agents


def test_greenfield_graph_has_a_parallel_fan_out_and_a_join():
    graph, _ = SCENARIOS["greenfield"]()
    layers = graph.topological_layers()
    assert any(len(layer) > 1 for layer in layers), "no parallel path in the graph"
    assert len(graph.nodes["release-readiness"].depends_on) >= 4, "release is not a join"


# -- greenfield ------------------------------------------------------------


def test_greenfield_run_succeeds(tmp_path):
    report = run_scenario("greenfield", tmp_path)
    assert report.status is RunStatus.SUCCEEDED, report.state.to_dict()["nodes"]
    assert report.metrics["success_rate"] == 1.0


def test_greenfield_produces_the_expected_artifacts(tmp_path):
    report = run_scenario("greenfield", tmp_path)
    for name in ("requirements", "work_breakdown", "architecture_decision_records",
                 "openapi_schema", "test_report", "security_review",
                 "api_reference", "release_readiness", "smoke_report"):
        assert name in report.state.artifacts, f"missing artifact {name}"
    assert (tmp_path / "artifacts" / "openapi.json").exists()


def test_greenfield_schema_is_real_and_valid(tmp_path):
    report = run_scenario("greenfield", tmp_path)
    schema = json.loads(report.state.artifacts["openapi_schema"].content)
    assert "/api/v1/links" in schema["paths"]
    assert "/{code}" in schema["paths"]


def test_greenfield_records_decision_lineage(tmp_path):
    report = run_scenario("greenfield", tmp_path)
    assert len(report.state.decisions) >= 8
    assert any(decision.derived_from for decision in report.state.decisions)


def test_greenfield_requires_approval_for_contract_and_release(tmp_path):
    report = run_scenario("greenfield", tmp_path, autonomy=Autonomy.SUPERVISED)
    approved = {entry["request"]["node_id"] for entry in report.state.pending_approvals}
    assert {"impl-schema", "release-readiness"} <= approved


def test_greenfield_halts_when_nobody_can_approve(tmp_path):
    report = run_scenario("greenfield", tmp_path, broker=HaltingApprovalBroker())
    assert report.status is RunStatus.SAFE_STOPPED
    assert (tmp_path / "state.json").exists()


def test_greenfield_audit_covers_the_full_lifecycle(tmp_path):
    report = run_scenario("greenfield", tmp_path)
    events = {event["event"] for event in report.audit}
    assert {"run.start", "node.start", "gate.pass", "policy.decision",
            "node.success", "run.finish"} <= events


# -- brownfield ------------------------------------------------------------


def test_brownfield_run_succeeds(tmp_path):
    report = run_scenario("brownfield", tmp_path)
    assert report.status is RunStatus.SUCCEEDED, report.state.to_dict()["nodes"]


def test_brownfield_impact_analysis_is_derived_from_the_real_import_graph(tmp_path):
    report = run_scenario("brownfield", tmp_path)
    impacted = report.state.fact("impacted_modules")
    # `service` imports `storage`, and `app` imports `service`, so both must
    # appear in the blast radius of a change to `storage`.
    assert {"storage", "service", "app"} <= set(impacted)
    assert report.state.fact("touches_public_api") is True


def test_brownfield_captures_a_baseline_before_implementation(tmp_path):
    report = run_scenario("brownfield", tmp_path)
    assert "regression_baseline" in report.state.artifacts
    baseline_finished = report.state.nodes["bf-baseline"].finished_at
    schema_started = report.state.nodes["impl-schema"].started_at
    assert baseline_finished is not None and schema_started is not None
    assert baseline_finished <= schema_started


def test_brownfield_verifies_the_rate_limit_control_behaviourally(tmp_path):
    report = run_scenario("brownfield", tmp_path)
    assert report.state.fact("control_rate_limiting_verified") is True


# -- ambiguous -------------------------------------------------------------


def test_ambiguous_run_safe_stops_without_answers(tmp_path):
    report = run_scenario("ambiguous", tmp_path)
    assert report.status is RunStatus.SAFE_STOPPED
    assert "clarification" in (report.stop_reason or "").lower()
    assert report.state.fact("open_questions"), "no questions were surfaced"
    # Nothing downstream may have executed on a guess.
    assert report.state.nodes["design-adr"].status is not NodeStatus.SUCCEEDED


def test_ambiguous_detects_each_undefined_term(tmp_path):
    report = run_scenario("ambiguous", tmp_path)
    questions = " ".join(report.state.fact("open_questions")).lower()
    assert "safe" in questions
    assert "abuse" in questions
    assert "deadline" in questions or "soon" in questions


def test_ambiguous_resumes_and_replans_once_answered(tmp_path):
    with open(os.path.join(REPO_ROOT, "examples", "clarifications.json"),
              encoding="utf-8") as handle:
        answers = json.load(handle)

    report = run_scenario("ambiguous", tmp_path, seed_overrides={"clarifications": answers})

    assert report.status is RunStatus.SUCCEEDED, report.state.to_dict()["nodes"]
    # The clarification answers introduced work the original plan did not have.
    assert report.metrics["replans"] >= 1
    grafted = {"impl-url-screening", "impl-abuse-controls"} & set(report.state.nodes)
    assert grafted, "no nodes were grafted from the clarification answers"
    for node_id in grafted:
        assert report.state.nodes[node_id].status is NodeStatus.SUCCEEDED


def test_ambiguous_grafted_nodes_are_real_dependencies(tmp_path):
    with open(os.path.join(REPO_ROOT, "examples", "clarifications.json"),
              encoding="utf-8") as handle:
        answers = json.load(handle)
    graph, seed = SCENARIOS["ambiguous"]()
    for node in graph.nodes.values():
        if "test_path" in node.params:
            node.params["test_path"] = "tests/shortener"
    seed["clarifications"] = answers
    orchestrator = Orchestrator(
        graph,
        config=EngineConfig(autonomy=Autonomy.SUPERVISED, workspace=REPO_ROOT,
                            output_dir=str(tmp_path), echo=False),
        broker=AutoApprovalBroker(),
    )
    orchestrator.run(seed_facts=seed)

    # req-decompose used to depend only on req-clarify; after the graft it must
    # also wait for the newly discovered work.
    decompose_deps = set(graph.nodes["req-decompose"].depends_on)
    assert decompose_deps & {"impl-url-screening", "impl-abuse-controls"}

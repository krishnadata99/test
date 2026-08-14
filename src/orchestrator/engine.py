"""The orchestration engine.

Execution model
---------------
The engine does **not** walk a list of tasks. Each tick it computes the live
ready-set -- nodes whose dependencies have all settled -- and dispatches every
ready node concurrently onto a bounded thread pool. Completion of any node
re-derives the ready-set, so a node whose own dependencies finished early
starts immediately rather than waiting for an artificial layer boundary. Joins
fall out of the same rule: a node with several dependencies simply is not ready
until all of them have settled.

Per-node lifecycle
------------------
1. **Entry gates** -- may pass, block, or declare the node not-applicable
   (``skip``, which is a success for downstream purposes, not a failure).
2. **Pre-execution policy** -- ALLOW / REQUIRE_APPROVAL / DENY.
3. **Approval** -- if required, ask the broker. A deferred answer halts the run
   for a human instead of guessing.
4. **Attempt loop** -- bounded retries with exponential backoff, skipping retry
   entirely for errors the policy marks non-retryable.
5. **Fallback** -- if attempts are exhausted, a declared fallback agent runs
   once. Degrading is preferable to failing when the graph says so.
6. **Post-execution policy** -- can still DENY, which triggers rollback.
7. **Exit gates** -- output quality. A failure here is a node failure.
8. **Commit** -- artifacts, decisions and facts merge into shared state; the
   re-planner then checks whether downstream results have gone stale.

Failure propagation
-------------------
A failed node blocks its transitive dependents rather than killing the run, so
independent branches finish and the operator gets a complete picture in one
pass. Rollback runs compensations in reverse topological order.
"""

from __future__ import annotations

import time
import traceback
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from .agents.base import AgentContext, build_agent
from .approvals import ApprovalBroker, HaltingApprovalBroker, approval_request_from_spec
from .gates import get_gate
from .graph import TaskGraph
from .observability import AuditLog, ReliabilityMetrics
from .policy import Effect, PolicyContext, PolicyEngine
from .replan import Replanner
from .state import RunState
from .types import (
    Autonomy,
    GateContext,
    NodeStatus,
    RunStatus,
    TaskResult,
    TaskSpec,
    TERMINAL_STATUSES,
)


@dataclass
class EngineConfig:
    autonomy: Autonomy = Autonomy.SUPERVISED
    max_parallelism: int = 4
    node_timeout_seconds: int = 600
    workspace: str = "."
    output_dir: str = "./runs"
    audit_path: str | None = None
    echo: bool = True
    checkpoint_every_node: bool = True
    # Hard ceiling on scheduling ticks; a corrupted graph must terminate.
    max_ticks: int = 500


@dataclass
class RunReport:
    run_id: str
    scenario: str
    status: RunStatus
    state: RunState
    metrics: dict[str, Any]
    per_node_metrics: list[dict]
    audit: list[dict]
    graph: dict
    stop_reason: str | None = None
    outputs: dict[str, str] = field(default_factory=dict)

    @property
    def succeeded(self) -> bool:
        return self.status is RunStatus.SUCCEEDED

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "scenario": self.scenario,
            "status": self.status.value,
            "stop_reason": self.stop_reason,
            "metrics": self.metrics,
            "per_node_metrics": self.per_node_metrics,
            "graph": self.graph,
            "state": self.state.to_dict(),
            "outputs": self.outputs,
        }


class SafeStop(Exception):
    """Raised internally to unwind to a clean, checkpointed stop."""


class Orchestrator:
    def __init__(
        self,
        graph: TaskGraph,
        *,
        config: EngineConfig | None = None,
        broker: ApprovalBroker | None = None,
        policy: PolicyEngine | None = None,
        llm: Any = None,
        run_id: str | None = None,
    ) -> None:
        self.graph = graph
        self.config = config or EngineConfig()
        self.broker = broker or HaltingApprovalBroker()
        self.policy = policy or PolicyEngine()
        self.llm = llm
        self.run_id = run_id or f"run-{uuid.uuid4().hex[:10]}"

        self.state = RunState(self.run_id, graph.name, self.config.workspace)
        self.audit = AuditLog(self.run_id, self.config.audit_path, echo=self.config.echo)
        self.metrics = ReliabilityMetrics()
        self.replanner = Replanner(graph, self.state)
        self._safe_stop_reason: str | None = None

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    def run(self, seed_facts: dict[str, Any] | None = None) -> RunReport:
        self.graph.validate()
        self.state.status = RunStatus.RUNNING
        if seed_facts:
            self.state.put_facts("__seed__", seed_facts)

        self.audit.emit(
            "run.start",
            scenario=self.graph.name,
            autonomy=self.config.autonomy.value,
            nodes=len(self.graph.nodes),
            parallelism=self.config.max_parallelism,
            approval_broker=self.broker.name,
        )

        try:
            self._schedule()
        except SafeStop:
            self.state.status = RunStatus.SAFE_STOPPED
            self.state.stop_reason = self._safe_stop_reason
            self.audit.emit("safe_stop", reason=self._safe_stop_reason)
        finally:
            self.metrics.finish()
            self.state.finished_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")

        if self.state.status is RunStatus.RUNNING:
            self.state.status = self._final_status()

        self.audit.emit(
            "run.finish",
            status=self.state.status.value,
            **{
                key: value
                for key, value in self.metrics.summary().items()
                if key in {"success_rate", "retry_count", "rollback_count",
                           "mttr_seconds", "end_to_end_seconds"}
            },
        )
        self.state.checkpoint(self.config.output_dir)
        return self._report()

    # ------------------------------------------------------------------
    # Scheduling
    # ------------------------------------------------------------------

    def _schedule(self) -> None:
        executor = ThreadPoolExecutor(max_workers=self.config.max_parallelism)
        in_flight: dict[Future, str] = {}
        ticks = 0
        try:
            while True:
                ticks += 1
                if ticks > self.config.max_ticks:  # pragma: no cover - safety net
                    self._safe_stop_reason = "scheduler exceeded max_ticks"
                    raise SafeStop

                for node_id in self._ready_nodes():
                    if node_id in in_flight.values():
                        continue
                    self.state.set_status(node_id, NodeStatus.RUNNING)
                    future = executor.submit(self._execute_node, node_id)
                    in_flight[future] = node_id

                if not in_flight:
                    if self._all_settled():
                        return
                    # Nothing runnable and nothing running: everything left is
                    # blocked behind a failure. Mark it and finish honestly.
                    self._block_unreachable()
                    return

                done = _wait_first(in_flight)
                for future in done:
                    node_id = in_flight.pop(future)
                    try:
                        future.result()
                    except SafeStop:
                        # Drain the rest so no thread keeps mutating state
                        # after we have decided to stop.
                        for pending in list(in_flight):
                            pending.cancel()
                        raise
                    except Exception as exc:  # pragma: no cover - defensive
                        # An engine fault is not an agent failure; record it as
                        # such so it is never mistaken for a bad artifact.
                        self.state.record(node_id).error = f"engine fault: {exc}"
                        self.audit.emit(
                            "node.failure",
                            node=node_id,
                            error=f"engine fault: {exc}",
                            traceback=traceback.format_exc(limit=3),
                        )
                        self.state.set_status(node_id, NodeStatus.FAILED)
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

    def _ready_nodes(self) -> list[str]:
        ready: list[str] = []
        for node_id, spec in self.graph.nodes.items():
            status = self.state.status_of(node_id)
            if status not in {NodeStatus.PENDING, NodeStatus.INVALIDATED}:
                continue
            upstream = [self.state.status_of(dep) for dep in spec.depends_on]
            if any(state not in TERMINAL_STATUSES for state in upstream):
                continue
            if any(
                state in {NodeStatus.FAILED, NodeStatus.BLOCKED, NodeStatus.ROLLED_BACK}
                for state in upstream
            ):
                self._mark_blocked(node_id, "an upstream node failed or was blocked")
                continue
            ready.append(node_id)
        return sorted(ready)

    def _all_settled(self) -> bool:
        return all(
            self.state.status_of(node_id) in TERMINAL_STATUSES
            for node_id in self.graph.nodes
        )

    def _block_unreachable(self) -> None:
        for node_id in self.graph.nodes:
            if self.state.status_of(node_id) not in TERMINAL_STATUSES:
                self._mark_blocked(node_id, "unreachable: upstream never completed")

    def _mark_blocked(self, node_id: str, reason: str) -> None:
        if self.state.status_of(node_id) in TERMINAL_STATUSES:
            return
        self.state.set_status(node_id, NodeStatus.BLOCKED)
        self.state.record(node_id).summary = reason
        self.metrics.nodes_blocked += 1
        self.audit.emit("node.blocked", node=node_id, reason=reason)

    # ------------------------------------------------------------------
    # Node execution
    # ------------------------------------------------------------------

    def _execute_node(self, node_id: str) -> None:
        spec = self.graph.nodes[node_id]
        record = self.state.record(node_id)
        record.started_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        started = time.monotonic()

        self.audit.emit(
            "node.start", node=node_id, stage=spec.stage,
            agent=spec.agent, impact=spec.impact.value,
        )

        # 1. Entry gates -------------------------------------------------
        if not self._run_entry_gates(spec):
            return

        # 2/3. Pre-execution policy and approval -------------------------
        if not self._authorize(spec, phase="pre", result=None):
            return

        # 4/5. Attempts and fallback -------------------------------------
        result = self._attempt_with_retries(spec)
        if result is None:  # safe-stopped mid-node
            return

        if not result.ok and spec.fallback_agent:
            self.audit.emit(
                "node.fallback", node=node_id,
                fallback=spec.fallback_agent, after_error=result.error,
            )
            fallback = self._invoke(spec, agent_name=spec.fallback_agent, attempt=record.attempts + 1)
            if fallback.ok:
                record.used_fallback = True
                self.metrics.timing(node_id).used_fallback = True
                result = fallback

        if not result.ok:
            self._fail(spec, result, started)
            return

        # 6. Post-execution policy ---------------------------------------
        if not self._authorize(spec, phase="post", result=result):
            self._rollback(spec, "post-execution policy denial")
            return

        # 7. Exit gates ---------------------------------------------------
        if not self._run_exit_gates(spec, result):
            self._fail(spec, TaskResult.failure("exit gate rejected the output",
                                                "exit_gate_failed"), started)
            return

        # 8. Commit -------------------------------------------------------
        self._commit(spec, result, started)

    def _attempt_with_retries(self, spec: TaskSpec) -> TaskResult | None:
        record = self.state.record(spec.id)
        policy = spec.retry
        result = TaskResult.failure("no attempt made", "not_attempted")

        for attempt in range(1, policy.max_attempts + 1):
            record.attempts = attempt
            self.metrics.record_attempt(spec.id)
            result = self._invoke(spec, agent_name=spec.agent, attempt=attempt)

            if result.safe_stop_reason:
                self._safe_stop_reason = f"{spec.id}: {result.safe_stop_reason}"
                self.state.absorb(spec.id, result)
                self.state.set_status(spec.id, NodeStatus.AWAITING_APPROVAL)
                raise SafeStop

            if result.ok:
                return result

            self.metrics.record_failure(spec.id)
            if not policy.is_retryable(result.error):
                self.audit.emit(
                    "node.retry_skipped", node=spec.id,
                    reason="error classified as non-retryable", error=result.error,
                )
                break
            if attempt < policy.max_attempts:
                delay = policy.delay_for(attempt)
                self.audit.emit(
                    "node.retry", node=spec.id, attempt=attempt,
                    next_attempt=attempt + 1, backoff_seconds=round(delay, 3),
                    error=result.error,
                )
                if delay:
                    time.sleep(delay)
        return result

    def _invoke(self, spec: TaskSpec, *, agent_name: str, attempt: int) -> TaskResult:
        context = AgentContext(
            run_id=self.run_id,
            spec=spec,
            blackboard=self._blackboard_view(),
            artifacts=dict(self.state.artifacts),
            workspace=self.config.workspace,
            output_dir=self.config.output_dir,
            attempt=attempt,
            llm=self.llm,
        )
        try:
            agent = build_agent(agent_name)
        except KeyError as exc:
            return TaskResult.failure("agent lookup failed", f"unsupported agent: {exc}")

        deadline = time.monotonic() + self.config.node_timeout_seconds
        result = agent.run(context)
        if time.monotonic() > deadline:
            return TaskResult.failure(
                "agent exceeded the node timeout",
                f"timeout after {self.config.node_timeout_seconds}s",
            )
        return result

    def _blackboard_view(self) -> dict[str, Any]:
        """Blackboard plus derived keys the policy engine and agents rely on."""
        view = self.state.blackboard()
        view["artifact_names"] = sorted(self.state.artifacts)
        view["run_id"] = self.run_id
        return view

    # ------------------------------------------------------------------
    # Gates, policy, approval
    # ------------------------------------------------------------------

    def _run_entry_gates(self, spec: TaskSpec) -> bool:
        record = self.state.record(spec.id)
        for gate_name in spec.entry_gates:
            verdict = get_gate(gate_name)(
                GateContext(
                    node_id=spec.id,
                    blackboard=self._blackboard_view(),
                    artifacts=dict(self.state.artifacts),
                )
            )
            record.gate_log.append(
                {"gate": gate_name, "kind": "entry", "passed": verdict.passed,
                 "skip": verdict.skip, "reason": verdict.reason}
            )
            if verdict.passed:
                self.audit.emit("gate.pass", node=spec.id, gate=gate_name,
                                kind="entry", reason=verdict.reason)
                continue
            self.audit.emit("gate.fail", node=spec.id, gate=gate_name,
                            kind="entry", reason=verdict.reason, skip=verdict.skip)
            if verdict.skip:
                self.state.set_status(spec.id, NodeStatus.SKIPPED)
                record.summary = f"skipped: {verdict.reason}"
                self.metrics.nodes_skipped += 1
                self.audit.emit("node.skip", node=spec.id, reason=verdict.reason)
            else:
                self._mark_blocked(spec.id, f"entry gate {gate_name}: {verdict.reason}")
            return False
        return True

    def _run_exit_gates(self, spec: TaskSpec, result: TaskResult) -> bool:
        record = self.state.record(spec.id)
        for gate_name in spec.exit_gates:
            verdict = get_gate(gate_name)(
                GateContext(
                    node_id=spec.id,
                    blackboard=self._blackboard_view(),
                    artifacts=dict(self.state.artifacts),
                    result=result,
                )
            )
            record.gate_log.append(
                {"gate": gate_name, "kind": "exit", "passed": verdict.passed,
                 "skip": False, "reason": verdict.reason}
            )
            event = "gate.pass" if verdict.passed else "gate.fail"
            self.audit.emit(event, node=spec.id, gate=gate_name,
                            kind="exit", reason=verdict.reason)
            if not verdict.passed:
                return False
        return True

    def _authorize(self, spec: TaskSpec, *, phase: str, result: TaskResult | None) -> bool:
        decision, fired = self.policy.evaluate(
            PolicyContext(
                spec=spec,
                autonomy=self.config.autonomy,
                blackboard=self._blackboard_view(),
                result=result,
                phase=phase,
            )
        )
        self.audit.emit(
            "policy.decision", node=spec.id, phase=phase,
            effect=decision.effect.value, rule=decision.rule, reason=decision.reason,
            also_fired=[item.rule for item in fired if item is not decision],
        )
        self.state.record(spec.id).gate_log.append(
            {"gate": f"policy:{decision.rule}", "kind": f"policy-{phase}",
             "passed": decision.effect is not Effect.DENY, "skip": False,
             "reason": decision.reason}
        )

        if decision.denied:
            self.metrics.policy_denials += 1
            self._mark_blocked(spec.id, f"policy denied ({decision.rule}): {decision.reason}")
            return False

        if not decision.needs_approval:
            return True

        request = approval_request_from_spec(self.run_id, spec, decision)
        self.metrics.approvals_requested += 1
        self.audit.emit("approval.request", node=spec.id, impact=spec.impact.value,
                        reason=decision.reason, broker=self.broker.name)
        response = self.broker.request(request)

        self.state.pending_approvals.append(
            {"request": request.to_dict(), "response": response.to_dict()}
        )

        if response.deferred:
            self.state.set_status(spec.id, NodeStatus.AWAITING_APPROVAL)
            self._safe_stop_reason = (
                f"awaiting human approval for {spec.id} ({decision.reason})"
            )
            self.audit.emit("approval.deferred", node=spec.id, note=response.note)
            raise SafeStop

        if not response.approved:
            self.audit.emit("approval.denied", node=spec.id,
                            approver=response.approver, note=response.note)
            self._mark_blocked(spec.id, f"approval denied by {response.approver}")
            return False

        self.metrics.approvals_granted += 1
        self.audit.emit("approval.granted", node=spec.id,
                        approver=response.approver, note=response.note)
        return True

    # ------------------------------------------------------------------
    # Commit, failure, rollback
    # ------------------------------------------------------------------

    def _commit(self, spec: TaskSpec, result: TaskResult, started: float) -> None:
        record = self.state.record(spec.id)
        # Snapshot what this node consumed, so drift can be detected later.
        record.input_fingerprints = {
            name: artifact.fingerprint
            for name, artifact in self.state.artifacts.items()
        }
        self.state.absorb(spec.id, result)
        duration = time.monotonic() - started
        record.duration_seconds = duration
        record.finished_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        self.state.set_status(spec.id, NodeStatus.SUCCEEDED)
        self.metrics.record_success(spec.id, duration)

        self.audit.emit(
            "node.success", node=spec.id, attempts=record.attempts,
            duration_ms=round(duration * 1000, 2),
            artifacts=[artifact.name for artifact in result.artifacts],
            decisions=len(result.decisions),
        )

        if result.requested_nodes:
            outcome = self.replanner.graft(spec.id, result.requested_nodes)
            self.metrics.replans += 1
            self.audit.emit("replan.triggered", node=spec.id, reason=outcome.reason)
            for added in outcome.added:
                self.audit.emit("replan.node_added", node=added, requested_by=spec.id)
            for rejected, why in outcome.rejected:
                self.audit.emit("replan.node_rejected", node=rejected, reason=why)

        drift = self.replanner.invalidate(spec.id)
        if drift.invalidated:
            self.metrics.replans += 1
            self.audit.emit("replan.triggered", node=spec.id, reason=drift.reason)
            for stale in drift.invalidated:
                self.audit.emit("node.invalidated", node=stale, because=spec.id)

        if self.config.checkpoint_every_node:
            self.state.checkpoint(self.config.output_dir)

    def _fail(self, spec: TaskSpec, result: TaskResult, started: float) -> None:
        record = self.state.record(spec.id)
        record.duration_seconds = time.monotonic() - started
        record.finished_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        record.error = result.error
        record.summary = result.summary
        self.state.set_status(spec.id, NodeStatus.FAILED)
        self.audit.emit(
            "node.failure", node=spec.id, attempts=record.attempts,
            error=result.error, summary=result.summary,
        )
        self._rollback(spec, f"node failed: {result.error}")

    def _rollback(self, spec: TaskSpec, reason: str) -> None:
        """Compensate this node and every completed node downstream of it.

        Reverse topological order: undo the newest side effects first, so a
        compensation never runs against state a later node still depends on.
        """
        order = [
            node_id
            for layer in reversed(self.graph.topological_layers())
            for node_id in layer
        ]
        candidates = [spec.id] + sorted(self.graph.transitive_dependents(spec.id))
        for node_id in order:
            if node_id not in candidates:
                continue
            node_spec = self.graph.nodes[node_id]
            if not node_spec.compensation_agent:
                continue
            record = self.state.record(node_id)
            if record.status not in {NodeStatus.SUCCEEDED, NodeStatus.FAILED}:
                continue
            self.audit.emit("node.rollback", node=node_id,
                            agent=node_spec.compensation_agent, reason=reason)
            outcome = self._invoke(
                node_spec, agent_name=node_spec.compensation_agent, attempt=1
            )
            record.rolled_back = True
            self.metrics.timing(node_id).rolled_back = True
            if node_id != spec.id:
                self.state.set_status(node_id, NodeStatus.ROLLED_BACK)
            self.audit.emit(
                "node.rollback_result", node=node_id,
                ok=outcome.ok, summary=outcome.summary,
            )

    # ------------------------------------------------------------------
    # Reporting
    # ------------------------------------------------------------------

    def _final_status(self) -> RunStatus:
        statuses = {node_id: self.state.status_of(node_id) for node_id in self.graph.nodes}
        if any(status is NodeStatus.AWAITING_APPROVAL for status in statuses.values()):
            return RunStatus.HALTED_FOR_APPROVAL
        if any(
            status in {NodeStatus.FAILED, NodeStatus.BLOCKED, NodeStatus.ROLLED_BACK}
            for status in statuses.values()
        ):
            return RunStatus.FAILED
        return RunStatus.SUCCEEDED

    def _report(self) -> RunReport:
        return RunReport(
            run_id=self.run_id,
            scenario=self.graph.name,
            status=self.state.status,
            state=self.state,
            metrics=self.metrics.summary(),
            per_node_metrics=self.metrics.per_node(),
            audit=self.audit.events(),
            graph=self.graph.to_dict(),
            stop_reason=self.state.stop_reason,
            outputs={
                name: artifact.path
                for name, artifact in self.state.artifacts.items()
                if artifact.path
            },
        )


def _wait_first(in_flight: dict[Future, str]) -> list[Future]:
    """Block until at least one future completes; return everything done.

    Polling with a short timeout (rather than ``concurrent.futures.wait``
    with FIRST_COMPLETED alone) keeps the loop responsive to futures that
    complete while we are processing an earlier one.
    """
    from concurrent.futures import FIRST_COMPLETED, wait

    done, _ = wait(list(in_flight), timeout=None, return_when=FIRST_COMPLETED)
    return list(done)

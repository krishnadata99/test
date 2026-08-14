"""Command-line interface for the orchestrator.

    python -m orchestrator run greenfield --autonomy supervised --approvals auto
    python -m orchestrator run ambiguous  --clarifications examples/clarifications.json
    python -m orchestrator plan brownfield
    python -m orchestrator inspect
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone

from .approvals import build_broker
from .engine import EngineConfig, Orchestrator
from .gates import registered_gates
from .llm import build_provider
from .policy import PolicyEngine
from .scenarios import SCENARIOS
from .types import Autonomy, RunStatus

# Exit codes are distinct so CI can branch: a run halted for approval is not
# the same outcome as a run that failed.
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_HALTED = 2
EXIT_USAGE = 64


def _repo_root() -> str:
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="orchestrator",
        description="Agentic SDLC orchestrator for the URL shortener.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    run = subparsers.add_parser("run", help="Execute a scenario end to end.")
    run.add_argument("scenario", choices=sorted(SCENARIOS))
    run.add_argument(
        "--autonomy",
        choices=[level.value for level in Autonomy],
        default=Autonomy.SUPERVISED.value,
        help="Autonomy ceiling for the run (default: supervised).",
    )
    run.add_argument(
        "--approvals",
        choices=["interactive", "preseeded", "halt", "auto"],
        default="auto",
        help="How approval requests are answered (default: auto, for demos).",
    )
    run.add_argument("--approvals-file", help="JSON file for the preseeded broker.")
    run.add_argument(
        "--clarifications",
        help="JSON file mapping open questions to answers (ambiguous scenario).",
    )
    run.add_argument("--parallelism", type=int, default=4)
    run.add_argument("--output-dir", default=None)
    run.add_argument("--quiet", action="store_true", help="Suppress the live trace.")
    run.add_argument("--json", action="store_true", help="Print the run report as JSON.")

    plan = subparsers.add_parser("plan", help="Show a scenario's graph without running it.")
    plan.add_argument("scenario", choices=sorted(SCENARIOS))
    plan.add_argument("--mermaid", action="store_true")

    subparsers.add_parser("inspect", help="List registered agents, gates and policy rules.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "run":
        return _cmd_run(args)
    if args.command == "plan":
        return _cmd_plan(args)
    if args.command == "inspect":
        return _cmd_inspect()
    return EXIT_USAGE  # pragma: no cover - argparse enforces this


def _cmd_run(args) -> int:
    graph, seed = SCENARIOS[args.scenario]()

    if args.clarifications:
        if not os.path.exists(args.clarifications):
            print(f"error: clarifications file not found: {args.clarifications}",
                  file=sys.stderr)
            return EXIT_USAGE
        with open(args.clarifications, encoding="utf-8") as handle:
            seed["clarifications"] = json.load(handle)

    workspace = _repo_root()
    output_dir = args.output_dir or os.path.join(
        workspace, "runs", f"{args.scenario}-{_timestamp()}"
    )
    os.makedirs(output_dir, exist_ok=True)

    try:
        broker = build_broker(args.approvals, approvals_file=args.approvals_file)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    config = EngineConfig(
        autonomy=Autonomy(args.autonomy),
        max_parallelism=args.parallelism,
        workspace=workspace,
        output_dir=output_dir,
        audit_path=os.path.join(output_dir, "audit.jsonl"),
        echo=not args.quiet,
    )

    orchestrator = Orchestrator(
        graph, config=config, broker=broker,
        policy=PolicyEngine(), llm=build_provider("auto"),
    )
    report = orchestrator.run(seed_facts=seed)

    with open(os.path.join(output_dir, "report.json"), "w", encoding="utf-8") as handle:
        json.dump(report.to_dict(), handle, indent=2, default=str)

    if args.json:
        print(json.dumps(report.to_dict(), indent=2, default=str))
    else:
        _print_summary(report, output_dir)

    if report.status is RunStatus.SUCCEEDED:
        return EXIT_OK
    if report.status in {RunStatus.SAFE_STOPPED, RunStatus.HALTED_FOR_APPROVAL}:
        return EXIT_HALTED
    return EXIT_FAILED


def _print_summary(report, output_dir: str) -> None:
    metrics = report.metrics
    print("\n" + "=" * 78)
    print(f"RUN {report.run_id}  scenario={report.scenario}  status={report.status.value}")
    if report.stop_reason:
        print(f"stop reason: {report.stop_reason}")
    print("=" * 78)

    print("\nNodes")
    print(f"  {'node':<26} {'status':<20} {'attempts':>8} {'seconds':>9}")
    for node_id in sorted(report.state.nodes):
        record = report.state.nodes[node_id]
        print(
            f"  {node_id:<26} {record.status.value:<20} "
            f"{record.attempts:>8} {record.duration_seconds:>9.3f}"
        )

    print("\nReliability")
    for key in (
        "success_rate", "nodes_executed", "nodes_succeeded", "nodes_skipped",
        "nodes_blocked", "retry_count", "retry_frequency", "rollback_count",
        "fallback_count", "mttr_seconds", "end_to_end_seconds",
        "approvals_requested", "approvals_granted", "policy_denials", "replans",
    ):
        print(f"  {key:<24} {metrics[key]}")

    if report.state.replans:
        print("\nRe-planning")
        for entry in report.state.replans:
            print(f"  {entry['reason']}")
            for added in entry["added"]:
                print(f"    + added   {added}")
            for stale in entry["invalidated"]:
                print(f"    ~ stale   {stale}")

    if report.state.pending_approvals:
        print("\nApprovals")
        for entry in report.state.pending_approvals:
            response = entry["response"]
            verdict = ("DEFERRED" if response["deferred"]
                       else "GRANTED" if response["approved"] else "DENIED")
            print(f"  {entry['request']['node_id']:<26} {verdict:<10} "
                  f"by {response['approver']}")

    print(f"\nArtifacts ({len(report.state.artifacts)})")
    for name, artifact in sorted(report.state.artifacts.items()):
        location = artifact.path or "(in-memory)"
        print(f"  {name:<32} {artifact.fingerprint}  {location}")

    print(f"\nDecision lineage ({len(report.state.decisions)} recorded)")
    for decision in report.state.decisions[:8]:
        print(f"  [{decision.node_id}] {decision.summary}")
    if len(report.state.decisions) > 8:
        print(f"  ... and {len(report.state.decisions) - 8} more (see report.json)")

    print(f"\nOutputs written to {output_dir}")
    print("  audit.jsonl   append-only event stream")
    print("  state.json    checkpointed run state")
    print("  report.json   full report incl. metrics and lineage")
    print("  artifacts/    generated documents, schema and reports")


def _cmd_plan(args) -> int:
    graph, seed = SCENARIOS[args.scenario]()
    if args.mermaid:
        print(graph.to_mermaid())
        return EXIT_OK

    print(f"scenario: {args.scenario}   mode: {seed.get('mode')}   nodes: {len(graph.nodes)}")
    print("\nExecution layers (nodes in the same layer may run concurrently):")
    for index, layer in enumerate(graph.topological_layers(), start=1):
        print(f"  layer {index}: {', '.join(layer)}")

    print("\nNodes:")
    for node_id in sorted(graph.nodes):
        spec = graph.nodes[node_id]
        print(f"\n  {node_id}  [{spec.stage}]  impact={spec.impact.value}")
        print(f"    {spec.description}")
        print(f"    agent={spec.agent}  depends_on={spec.depends_on or '-'}")
        print(f"    entry_gates={spec.entry_gates or '-'}  exit_gates={spec.exit_gates or '-'}")
        print(f"    retry: max_attempts={spec.retry.max_attempts} "
              f"backoff={spec.retry.backoff_seconds}s  "
              f"fallback={spec.fallback_agent or '-'}  "
              f"compensation={spec.compensation_agent or '-'}")
        if spec.tags:
            print(f"    tags={spec.tags}")
    return EXIT_OK


def _cmd_inspect() -> int:
    from .agents import registered_agents

    print("Agents:")
    for name in registered_agents():
        print(f"  {name}")
    print("\nGates:")
    for name in registered_gates():
        print(f"  {name}")
    print("\nPolicy rules:")
    for rule in PolicyEngine().describe():
        print(f"  [{rule['domain']:<14}] {rule['name']}")
        print(f"                   {rule['description']}")
    print("\nAutonomy levels:")
    for level in Autonomy:
        print(f"  {level.value}")
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

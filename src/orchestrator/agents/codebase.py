"""Brownfield codebase reasoning.

Builds a real import graph of the product package by parsing every module with
``ast``, then answers the question a brownfield change actually turns on: *if I
touch module X, what else can break?* That is the reverse-reachable set in the
import graph, not the set of files whose names look related.
"""

from __future__ import annotations

import ast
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


def build_import_graph(package_root: str, package: str) -> dict[str, set[str]]:
    """Map ``module -> set of sibling modules it imports``."""
    graph: dict[str, set[str]] = {}
    for directory, _, filenames in os.walk(package_root):
        for filename in sorted(filenames):
            if not filename.endswith(".py"):
                continue
            path = os.path.join(directory, filename)
            relative = os.path.relpath(path, package_root)
            module = relative[:-3].replace(os.sep, ".").removesuffix(".__init__")
            module = module or "__init__"
            graph.setdefault(module, set())
            with open(path, encoding="utf-8") as handle:
                try:
                    tree = ast.parse(handle.read())
                except SyntaxError:
                    continue
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    # `from .storage import X` -> level 1, module "storage"
                    if node.level and node.module:
                        graph[module].add(node.module.split(".")[0])
                    elif node.module and node.module.startswith(f"{package}."):
                        graph[module].add(node.module.split(".")[1])
                    elif node.level and not node.module:
                        for alias in node.names:
                            graph[module].add(alias.name.split(".")[0])
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith(f"{package}."):
                            graph[module].add(alias.name.split(".")[1])
    # Drop edges to things that are not modules in this package.
    known = set(graph)
    return {module: {dep for dep in deps if dep in known and dep != module}
            for module, deps in graph.items()}


def reverse_reachable(graph: dict[str, set[str]], seeds: list[str]) -> set[str]:
    """Everything that transitively imports any seed module."""
    importers: dict[str, set[str]] = {module: set() for module in graph}
    for module, deps in graph.items():
        for dep in deps:
            importers.setdefault(dep, set()).add(module)
    seen: set[str] = set()
    frontier = [seed for seed in seeds if seed in graph]
    while frontier:
        current = frontier.pop()
        for importer in importers.get(current, set()):
            if importer not in seen:
                seen.add(importer)
                frontier.append(importer)
    return seen


@register("codebase_analyst")
class CodebaseAnalyst(BaseAgent):
    """Produce the impact map that the ``has_impact_analysis`` gate requires."""

    def execute(self, context: AgentContext) -> TaskResult:
        package = context.param("package", "shortener")
        package_root = os.path.join(context.workspace, "src", package)
        if not os.path.isdir(package_root):
            return TaskResult.failure(
                f"package root {package_root} not found",
                "validation: package root does not exist",
            )

        graph = build_import_graph(package_root, package)
        seeds = list(context.param("change_targets", []))
        if not seeds:
            return TaskResult.failure(
                "no change targets supplied",
                "validation: 'change_targets' parameter is required for brownfield analysis",
            )

        unknown = [seed for seed in seeds if seed not in graph]
        if unknown:
            return TaskResult.failure(
                f"unknown change target(s): {', '.join(unknown)}",
                f"validation: modules not in package: {unknown}",
            )

        blast_radius = reverse_reachable(graph, seeds)
        impacted = sorted(set(seeds) | blast_radius)

        # Which of those are on the public HTTP surface? Those force change
        # control, which is why the flag is written to the blackboard.
        public_surface = sorted(module for module in impacted if module in {"api", "app"})

        body = _render_impact(package, graph, seeds, impacted, public_surface)
        path = _write(context, "impact-analysis.md", body)

        return TaskResult(
            ok=True,
            summary=(
                f"{len(seeds)} target(s) -> {len(impacted)} impacted module(s); "
                f"public surface touched: {bool(public_surface)}"
            ),
            artifacts=[
                Artifact(name="impact_map", kind="report", path=path, content=body,
                         metadata={"impacted": impacted, "public_surface": public_surface})
            ],
            decisions=[
                context.decision(
                    summary="Scope the change by reverse import reachability",
                    rationale=(
                        "The blast radius of editing a module is the set of modules that "
                        "transitively import it. Judging impact by filename similarity or "
                        "by directory would miss `app.py`, which imports almost everything."
                    ),
                    alternatives=[
                        "Manual reviewer judgement (rejected: not reproducible)",
                        "Whole-package regression only (rejected: gives no scoping signal)",
                    ],
                    derived_from=["requirements"],
                )
            ],
            facts={
                "impacted_modules": impacted,
                "change_targets": seeds,
                "import_graph": {module: sorted(deps) for module, deps in graph.items()},
                "touches_public_api": bool(public_surface),
            },
            metrics={
                "impacted_modules": float(len(impacted)),
                "modules_total": float(len(graph)),
                "blast_radius_ratio": round(len(impacted) / max(1, len(graph)), 4),
            },
        )


def _render_impact(
    package: str,
    graph: dict[str, set[str]],
    seeds: list[str],
    impacted: list[str],
    public_surface: list[str],
) -> str:
    lines = [
        f"# Impact analysis: `{package}`",
        "",
        f"- modules in package: **{len(graph)}**",
        f"- change targets: {', '.join(f'`{seed}`' for seed in seeds)}",
        f"- impacted (targets + transitive importers): **{len(impacted)}**",
        f"- blast radius: **{len(impacted) / max(1, len(graph)):.0%}** of the package",
        "",
        "## Impacted modules",
        "",
    ]
    for module in impacted:
        role = "target" if module in seeds else "transitive importer"
        lines.append(f"- `{package}.{module}` — {role}")
    lines += ["", "## Public HTTP surface", ""]
    if public_surface:
        lines.append(
            "The change reaches "
            + ", ".join(f"`{module}`" for module in public_surface)
            + ", which serve the public API. The `change_control.public_api` policy rule "
              "will require human approval before implementation proceeds."
        )
    else:
        lines.append("No public HTTP modules are impacted; change control is not triggered.")
    lines += ["", "## Import graph", "", "```mermaid", "flowchart LR"]
    for module in sorted(graph):
        for dep in sorted(graph[module]):
            lines.append(f"  {module} --> {dep}")
    lines += ["```", ""]
    return "\n".join(lines)

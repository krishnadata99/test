"""The SDLC dependency graph.

This is the structure that makes the orchestration non-linear. Nodes declare
``depends_on``; the engine derives a ready-set every tick rather than walking a
fixed list, which gives sequential and parallel paths for free:

* a node with one dependency is a sequential step;
* several nodes sharing one dependency fan out and run concurrently;
* a node depending on several nodes is a synchronisation barrier (a join) --
  it becomes ready only when *every* upstream node has settled.

The graph is mutable at runtime (:meth:`add_node`) because agents can request
extra work; every mutation is re-validated for acyclicity before it is accepted.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .types import TaskSpec


class GraphError(Exception):
    """Structural problem with the graph (cycle, dangling edge, duplicate id)."""


@dataclass
class TaskGraph:
    name: str
    nodes: dict[str, TaskSpec] = field(default_factory=dict)

    # -- construction -----------------------------------------------------

    @classmethod
    def from_specs(cls, name: str, specs: list[TaskSpec]) -> "TaskGraph":
        graph = cls(name=name)
        for spec in specs:
            graph.add_node(spec, validate=False)
        graph.validate()
        return graph

    def add_node(self, spec: TaskSpec, *, validate: bool = True) -> None:
        if spec.id in self.nodes:
            raise GraphError(f"duplicate node id {spec.id!r}")
        self.nodes[spec.id] = spec
        if validate:
            try:
                self.validate()
            except GraphError:
                # Never leave the graph in a broken state after a rejected
                # runtime mutation.
                del self.nodes[spec.id]
                raise

    def add_dependency(self, node_id: str, depends_on: str) -> None:
        if node_id not in self.nodes:
            raise GraphError(f"unknown node {node_id!r}")
        if depends_on not in self.nodes:
            raise GraphError(f"unknown dependency {depends_on!r}")
        spec = self.nodes[node_id]
        if depends_on in spec.depends_on:
            return
        spec.depends_on.append(depends_on)
        try:
            self.validate()
        except GraphError:
            spec.depends_on.remove(depends_on)
            raise

    # -- structure --------------------------------------------------------

    def validate(self) -> None:
        for node_id, spec in self.nodes.items():
            for dependency in spec.depends_on:
                if dependency not in self.nodes:
                    raise GraphError(
                        f"node {node_id!r} depends on unknown node {dependency!r}"
                    )
                if dependency == node_id:
                    raise GraphError(f"node {node_id!r} depends on itself")
        cycle = self.find_cycle()
        if cycle:
            raise GraphError("dependency cycle detected: " + " -> ".join(cycle))

    def find_cycle(self) -> list[str] | None:
        """Iterative DFS with colouring. Returns the cycle path if one exists."""
        WHITE, GREY, BLACK = 0, 1, 2
        colour = {node_id: WHITE for node_id in self.nodes}
        parent: dict[str, str | None] = {node_id: None for node_id in self.nodes}

        for root in self.nodes:
            if colour[root] != WHITE:
                continue
            stack: list[tuple[str, bool]] = [(root, False)]
            while stack:
                node_id, finished = stack.pop()
                if finished:
                    colour[node_id] = BLACK
                    continue
                if colour[node_id] == GREY:
                    continue
                colour[node_id] = GREY
                stack.append((node_id, True))
                for dependency in self.nodes[node_id].depends_on:
                    if colour[dependency] == GREY:
                        path = [dependency, node_id]
                        cursor = parent[node_id]
                        while cursor is not None and cursor != dependency:
                            path.append(cursor)
                            cursor = parent[cursor]
                        path.append(dependency)
                        return list(reversed(path))
                    if colour[dependency] == WHITE:
                        parent[dependency] = node_id
                        stack.append((dependency, False))
        return None

    def dependents_of(self, node_id: str) -> list[str]:
        """Direct successors -- nodes that list ``node_id`` as a dependency."""
        return [
            other_id
            for other_id, spec in self.nodes.items()
            if node_id in spec.depends_on
        ]

    def transitive_dependents(self, node_id: str) -> set[str]:
        """Everything downstream. Used by rollback and by re-planning."""
        seen: set[str] = set()
        frontier = list(self.dependents_of(node_id))
        while frontier:
            current = frontier.pop()
            if current in seen:
                continue
            seen.add(current)
            frontier.extend(self.dependents_of(current))
        return seen

    def topological_layers(self) -> list[list[str]]:
        """Nodes grouped into waves that may execute in parallel.

        Used for visualisation and planning; the engine schedules from the
        live ready-set instead, so a slow node in layer N never blocks an
        unrelated node in layer N+1 whose own dependencies are already done.
        """
        remaining = {node_id: set(spec.depends_on) for node_id, spec in self.nodes.items()}
        layers: list[list[str]] = []
        while remaining:
            layer = sorted(
                node_id for node_id, deps in remaining.items() if not deps
            )
            if not layer:
                raise GraphError("dependency cycle detected while layering")
            layers.append(layer)
            for node_id in layer:
                del remaining[node_id]
            for deps in remaining.values():
                deps.difference_update(layer)
        return layers

    def roots(self) -> list[str]:
        return sorted(node_id for node_id, spec in self.nodes.items() if not spec.depends_on)

    def leaves(self) -> list[str]:
        return sorted(node_id for node_id in self.nodes if not self.dependents_of(node_id))

    # -- rendering --------------------------------------------------------

    def to_mermaid(self) -> str:
        """Render as a Mermaid flowchart for the architecture docs."""
        lines = ["flowchart TD"]
        stages: dict[str, list[str]] = {}
        for node_id, spec in self.nodes.items():
            stages.setdefault(spec.stage, []).append(node_id)
        for stage, node_ids in stages.items():
            lines.append(f'  subgraph {stage}["{stage}"]')
            for node_id in sorted(node_ids):
                label = self.nodes[node_id].description.replace('"', "'")
                lines.append(f'    {_safe(node_id)}["{node_id}<br/>{label}"]')
            lines.append("  end")
        for node_id, spec in self.nodes.items():
            for dependency in spec.depends_on:
                lines.append(f"  {_safe(dependency)} --> {_safe(node_id)}")
        return "\n".join(lines)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "nodes": {node_id: spec.to_dict() for node_id, spec in self.nodes.items()},
            "layers": self.topological_layers(),
        }


def _safe(node_id: str) -> str:
    return node_id.replace("-", "_").replace(".", "_")

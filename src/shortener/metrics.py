"""Minimal in-process metrics registry with a Prometheus text exposition.

Deliberately dependency-free. If this graduated to production it would be
replaced by ``prometheus_client``; the surface used here (``inc``/``observe``)
is the same shape, so the swap is mechanical.
"""

from __future__ import annotations

import threading
from collections import defaultdict


class MetricsRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = defaultdict(float)
        self._histograms: dict[str, list[float]] = defaultdict(list)

    def inc(self, name: str, value: float = 1.0, **labels: str) -> None:
        key = (name, tuple(sorted(labels.items())))
        with self._lock:
            self._counters[key] += value

    def observe(self, name: str, value: float) -> None:
        with self._lock:
            samples = self._histograms[name]
            samples.append(value)
            # Bound memory; percentiles over a rolling window are good enough
            # for a prototype and avoid an unbounded list.
            if len(samples) > 10_000:
                del samples[: len(samples) - 10_000]

    def snapshot(self) -> dict:
        with self._lock:
            counters = {
                self._render_key(name, labels): value
                for (name, labels), value in self._counters.items()
            }
            histograms = {
                name: _summary(list(samples)) for name, samples in self._histograms.items()
            }
        return {"counters": counters, "histograms": histograms}

    def render_prometheus(self) -> str:
        snap = self.snapshot()
        lines: list[str] = []
        for key, value in sorted(snap["counters"].items()):
            lines.append(f"{key} {value}")
        for name, summary in sorted(snap["histograms"].items()):
            for stat, value in summary.items():
                lines.append(f"{name}_{stat} {value}")
        return "\n".join(lines) + "\n"

    @staticmethod
    def _render_key(name: str, labels: tuple[tuple[str, str], ...]) -> str:
        if not labels:
            return name
        rendered = ",".join(f'{key}="{value}"' for key, value in labels)
        return f"{name}{{{rendered}}}"


def _summary(samples: list[float]) -> dict[str, float]:
    if not samples:
        return {"count": 0, "avg": 0.0, "p50": 0.0, "p95": 0.0, "max": 0.0}
    ordered = sorted(samples)
    def percentile(fraction: float) -> float:
        index = min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))
        return round(ordered[index], 6)
    return {
        "count": len(ordered),
        "avg": round(sum(ordered) / len(ordered), 6),
        "p50": percentile(0.50),
        "p95": percentile(0.95),
        "max": round(ordered[-1], 6),
    }

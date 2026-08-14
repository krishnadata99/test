"""Scenario definitions: greenfield, brownfield, ambiguous."""

from .ambiguous import build as build_ambiguous
from .brownfield import build as build_brownfield
from .greenfield import build as build_greenfield

SCENARIOS = {
    "greenfield": build_greenfield,
    "brownfield": build_brownfield,
    "ambiguous": build_ambiguous,
}

__all__ = ["SCENARIOS", "build_greenfield", "build_brownfield", "build_ambiguous"]

"""Agent package.

Importing this module registers every built-in agent. The registry is
populated by import side effect, so scenario definitions can refer to agents by
name without importing each module.
"""

from . import codebase, delivery, design, implementation, requirements, verification  # noqa: F401
from .base import Agent, AgentContext, BaseAgent, build_agent, register, registered_agents

__all__ = [
    "Agent",
    "AgentContext",
    "BaseAgent",
    "build_agent",
    "register",
    "registered_agents",
]

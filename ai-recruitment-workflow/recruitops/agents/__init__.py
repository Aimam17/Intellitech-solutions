"""Agents register their job handlers on import (see agents.base.REGISTRY)."""

from recruitops.agents import (  # noqa: F401
    assessment,
    communication,
    delivery,
    discovery,
    intake,
    lifecycle,
    packages,
    qualification,
)

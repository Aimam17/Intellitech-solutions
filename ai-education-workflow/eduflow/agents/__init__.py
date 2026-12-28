"""The nine agents (section 03). Importing this package registers every job handler."""

from eduflow.agents import documents, grading, learning, operations  # noqa: F401
from eduflow.agents.base import REGISTRY  # noqa: F401

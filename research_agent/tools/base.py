"""Abstract base class for research agent tools."""

from __future__ import annotations

from abc import ABC, abstractmethod
import json
from typing import Any

from research_agent.models import ToolResult


class BaseTool(ABC):
    """Self-contained interface implemented by all domain tools."""

    name: str = ""
    description: str = ""
    input_schema: dict[str, Any] = {}

    @abstractmethod
    def canonical_key(self, args: dict[str, Any]) -> str:
        """Return a deterministic deduplication key for tool arguments.

        Implementations must use safe .get() lookups and defaults so missing or
        malformed arguments never raise KeyError or TypeError.
        """

    @abstractmethod
    def execute(self, args: dict[str, Any]) -> ToolResult:
        """Execute the tool and return a structured ToolResult."""

    def describe_for_prompt(self) -> str:
        """Return a concise tool description and JSON schema for planner prompts."""
        schema_str = json.dumps(self.input_schema, ensure_ascii=False)
        return f"- {self.name}: {self.description}\n  input_schema: {schema_str}"

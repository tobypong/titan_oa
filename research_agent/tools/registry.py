"""Plug-in registry for research agent tools."""

from __future__ import annotations

from research_agent.tools.base import BaseTool


class ToolRegistry:
    """In-memory registry mapping tool names to BaseTool instances."""

    def __init__(self) -> None:
        self._tools: dict[str, BaseTool] = {}

    def register(self, tool: BaseTool) -> None:
        if not tool.name or not tool.name.strip():
            raise ValueError("Tool must define a non-empty 'name'.")
        self._tools[tool.name.strip()] = tool

    def get(self, name: str) -> BaseTool | None:
        return self._tools.get((name or "").strip())

    def list_tools(self) -> list[BaseTool]:
        return list(self._tools.values())

    def describe_for_prompt(self) -> str:
        if not self._tools:
            return "(no tools registered)"
        return "\n".join(tool.describe_for_prompt() for tool in self._tools.values())

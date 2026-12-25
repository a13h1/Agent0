"""Typed tool registry with strict Pydantic argument validation and dynamic filtering."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel

from agento.domain.security import RiskTier, Sensitivity, TrustLevel


class ToolExecutionResult(BaseModel):
    """Result returned by executing a tool."""

    output: str
    sensitivity: Sensitivity
    trust_level: TrustLevel
    is_error: bool = False
    metadata: dict[str, Any] = {}


@dataclass(frozen=True)
class ToolDefinition:
    """Declarative specification of a single capability exposed to the agent."""

    name: str
    description: str
    args_model: type[BaseModel]
    risk_tier: RiskTier
    sensitivity: Sensitivity
    trust_level: TrustLevel
    handler: Callable[[BaseModel], Awaitable[str]]
    tags: tuple[str, ...] = field(default_factory=tuple)
    preview_fn: Callable[[BaseModel], str] | None = None

    def json_schema(self) -> dict[str, Any]:
        schema = self.args_model.model_json_schema()
        schema.pop("title", None)
        return schema

    def render_preview(self, validated_args: BaseModel) -> str:
        if self.preview_fn is not None:
            return self.preview_fn(validated_args)
        return f"Tool `{self.name}` with args: {validated_args.model_dump_json()}"


class ToolRegistry:
    """Manages registered tools, validation, and deterministic prefix-stable filtering."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolDefinition] = {}

    def register(self, tool: ToolDefinition) -> None:
        if tool.name in self._tools:
            raise ValueError(f"Duplicate tool registration: {tool.name}")
        self._tools[tool.name] = tool

    def get(self, name: str) -> ToolDefinition | None:
        return self._tools.get(name)

    def all_tools(self) -> list[ToolDefinition]:
        # Always sorted by name for byte-identical prompt-prefix caching
        return [self._tools[name] for name in sorted(self._tools)]

    def select_tools(self, query: str, *, max_tools: int = 6) -> list[ToolDefinition]:
        """Select up to max_tools relevant tools, sorted deterministically by name."""
        all_items = self.all_tools()
        if len(all_items) <= max_tools:
            return all_items

        tokens = {tok.lower() for tok in query.split() if len(tok) > 2}

        def score(tool: ToolDefinition) -> tuple[int, str]:
            haystack = f"{tool.name} {tool.description} {' '.join(tool.tags)}".lower()
            hits = sum(1 for tok in tokens if tok in haystack)
            return (-hits, tool.name)

        ranked = sorted(all_items, key=score)[:max_tools]
        return sorted(ranked, key=lambda t: t.name)

    def validate_args(self, name: str, raw_args: dict[str, Any]) -> BaseModel:
        tool = self._tools.get(name)
        if tool is None:
            raise ValueError(f"Unknown tool: {name}")
        return tool.args_model.model_validate(raw_args)

    @staticmethod
    def to_openai_schemas(tools: list[ToolDefinition]) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.json_schema(),
                },
            }
            for t in tools
        ]

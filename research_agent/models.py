"""Core typed data models for the research agent framework."""

from __future__ import annotations

from dataclasses import dataclass, field, is_dataclass
from typing import Any


def _to_primitive(value: Any) -> Any:
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return value.to_dict()
    if is_dataclass(value) and not isinstance(value, type):
        return {k: _to_primitive(getattr(value, k)) for k in value.__dataclass_fields__}
    if isinstance(value, dict):
        return {str(k): _to_primitive(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_primitive(item) for item in value]
    return value


class SerializableMixin:
    def to_dict(self) -> dict[str, Any]:
        return {
            field_name: _to_primitive(getattr(self, field_name))
            for field_name in self.__dataclass_fields__  # type: ignore[attr-defined]
        }


@dataclass
class EvidenceItem(SerializableMixin):
    id: str
    source_type: str  # "wikipedia" | "arxiv" | "fred"
    title: str
    url: str
    snippet: str
    identifier: str = ""
    published_date: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ToolCallRequest(SerializableMixin):
    tool_name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass
class ToolResult(SerializableMixin):
    tool_name: str
    canonical_key: str
    success: bool
    summary: str
    evidence: list[EvidenceItem] = field(default_factory=list)
    raw_payload: Any = None
    error: str | None = None
    error_type: str | None = None
    latency_ms: float = 0.0
    retries: int = 0
    fallback_used: bool = False
    fallback_from: str | None = None


@dataclass
class StepTrace(SerializableMixin):
    step_index: int
    reasoning: str
    decision: str  # "call_tool" | "duplicate_blocked" | "synthesize" | "refuse"
    tool_call: ToolCallRequest | None = None
    tool_result: ToolResult | None = None
    latency_ms: float = 0.0


@dataclass
class CitationVerification(SerializableMixin):
    total_citations: int
    valid_citations: list[int] = field(default_factory=list)
    invalid_citations: list[int] = field(default_factory=list)
    uncited_evidence_ids: list[str] = field(default_factory=list)
    grounded_ratio: float = 1.0
    warnings: list[str] = field(default_factory=list)


@dataclass
class RunTrace(SerializableMixin):
    run_id: str
    query: str
    mode: str  # "multi-step" | "single-pass"
    provider: str
    model: str
    created_at: str
    total_latency_ms: float
    steps: list[StepTrace] = field(default_factory=list)
    final_answer: str = ""
    citation_verification: CitationVerification | None = None
    status: str = "completed"  # "completed" | "refused" | "max_steps_reached" | "failed"
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class AgentResponse(SerializableMixin):
    run_id: str
    query: str
    mode: str
    answer: str
    evidence: list[EvidenceItem]
    citation_verification: CitationVerification
    trace: RunTrace
    out_of_scope: bool = False

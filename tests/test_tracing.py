"""Offline tests for SQLite + JSON TraceStore persistence and lookup."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3

from research_agent.models import (
    CitationVerification,
    EvidenceItem,
    RunTrace,
    StepTrace,
    ToolCallRequest,
    ToolResult,
)
from research_agent.tracing import TraceStore


def _make_sample_trace(
    run_id: str,
    created_at: str,
    query: str = "What is Basel III?",
    status: str = "completed",
) -> RunTrace:
    ev = EvidenceItem(
        id="1",
        source_type="wikipedia",
        title="Basel III",
        url="https://en.wikipedia.org/wiki/Basel_III",
        snippet="Basel III is an international regulatory accord.",
        identifier="12345",
    )
    tr = ToolResult(
        tool_name="wikipedia",
        canonical_key="query=basel iii|max=3",
        success=True,
        summary="Retrieved Basel III",
        evidence=[ev],
        raw_payload={"rest_enriched": True},
        latency_ms=12.5,
        retries=1,
        fallback_used=True,
        fallback_from="arxiv",
    )
    steps = [
        StepTrace(
            step_index=0,
            reasoning="Search Basel III",
            decision="call_tool",
            tool_call=ToolCallRequest(tool_name="wikipedia", arguments={"query": "Basel III"}),
            tool_result=tr,
            latency_ms=15.0,
        ),
        StepTrace(
            step_index=1,
            reasoning="Blocked repeat call",
            decision="duplicate_blocked",
            tool_call=ToolCallRequest(tool_name="wikipedia", arguments={"query": "Basel III"}),
            tool_result=None,
            latency_ms=1.0,
        ),
        StepTrace(
            step_index=2,
            reasoning="Ready to synthesize",
            decision="synthesize",
            latency_ms=2.0,
        ),
    ]
    return RunTrace(
        run_id=run_id,
        query=query,
        mode="multi-step",
        provider="gemini",
        model="gemini-2.5-flash",
        created_at=created_at,
        total_latency_ms=100.0,
        steps=steps,
        final_answer="## Answer\nBasel III [1].",
        citation_verification=CitationVerification(
            total_citations=1,
            valid_citations=[1],
            grounded_ratio=1.0,
        ),
        status=status,
        metadata={"out_of_scope": False, "evidence_count": 1},
    )


def test_tracestore_creates_tables_and_json_file(tmp_traces_dir: Path) -> None:
    store = TraceStore(tmp_traces_dir)
    trace = _make_sample_trace("abc123456789", "2026-12-30T01:00:00+00:00")
    json_path = store.save_trace(trace)

    assert json_path == tmp_traces_dir / "abc123456789.json"
    assert json_path.is_file()
    assert store.db_path.is_file()

    with sqlite3.connect(store.db_path) as conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert {"runs", "steps", "tool_calls"}.issubset(tables)
        assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM steps").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM tool_calls").fetchone()[0] == 2


def test_tracestore_list_newest_first_and_limit(tmp_traces_dir: Path) -> None:
    store = TraceStore(tmp_traces_dir)
    store.save_trace(_make_sample_trace("run_old_111", "2026-12-30T01:00:00+00:00", query="Old"))
    store.save_trace(_make_sample_trace("run_mid_222", "2026-12-30T02:00:00+00:00", query="Mid"))
    store.save_trace(_make_sample_trace("run_new_333", "2026-12-30T03:00:00+00:00", query="New"))

    all_traces = store.list_traces(limit=10)
    assert [t["run_id"] for t in all_traces] == ["run_new_333", "run_mid_222", "run_old_111"]

    limited = store.list_traces(limit=2)
    assert len(limited) == 2
    assert [t["run_id"] for t in limited] == ["run_new_333", "run_mid_222"]


def test_tracestore_get_trace_exact_prefix_ambiguous_missing_and_sqlite_fallback(
    tmp_traces_dir: Path,
) -> None:
    store = TraceStore(tmp_traces_dir)
    t1 = _make_sample_trace("deadbeef1111", "2026-12-30T01:00:00+00:00", query="Query 1")
    t2 = _make_sample_trace("deadbeef2222", "2026-12-30T02:00:00+00:00", query="Query 2")
    p1 = store.save_trace(t1)
    store.save_trace(t2)

    # Exact match
    exact = store.get_trace("deadbeef1111")
    assert exact is not None
    assert exact["query"] == "Query 1"

    # Unique prefix match
    prefixed = store.get_trace("deadbeef2")
    assert prefixed is not None
    assert prefixed["run_id"] == "deadbeef2222"

    # Ambiguous prefix -> None
    assert store.get_trace("deadbeef") is None

    # Missing ID / empty -> None
    assert store.get_trace("nonexistent") is None
    assert store.get_trace("") is None

    # Delete JSON file and verify SQLite reconstruction fallback
    p1.unlink()
    assert not p1.exists()
    reconstructed = store.get_trace("deadbeef1111")
    assert reconstructed is not None
    assert reconstructed["run_id"] == "deadbeef1111"
    assert reconstructed["final_answer"] == "## Answer\nBasel III [1]."
    assert len(reconstructed["steps"]) == 3
    assert reconstructed["steps"][0]["tool_result"]["fallback_used"] is True
    assert reconstructed["steps"][0]["tool_result"]["fallback_from"] == "arxiv"
    assert reconstructed["steps"][1]["decision"] == "duplicate_blocked"
    assert json.loads(json.dumps(reconstructed))["citation_verification"]["grounded_ratio"] == 1.0

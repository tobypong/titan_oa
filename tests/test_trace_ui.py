"""100% offline tests for the Research Agent Trace Visualizer Web UI."""

from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import re
import subprocess
import sys
import threading
from typing import Iterator

import httpx

from research_agent.models import (
    CitationVerification,
    EvidenceItem,
    RunTrace,
    StepTrace,
    ToolCallRequest,
    ToolResult,
)
from research_agent.trace_ui import create_trace_ui_server
from research_agent.tracing import TraceStore


@contextmanager
def _running_trace_ui_server(
    traces_dir: Path | None,
    sample_dir: Path | None,
) -> Iterator[str]:
    server = create_trace_ui_server(
        host="127.0.0.1",
        port=0,
        traces_dir=traces_dir,
        sample_dir=sample_dir,
    )
    port = server.server_address[1]
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.05},
        daemon=True,
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _make_sample_trace(
    run_id: str,
    created_at: str,
    *,
    query: str = "What is Basel III?",
    final_answer: str = "## Answer\nBasel III sets bank capital rules [1].",
    snippet: str = "Basel III is a global regulatory framework.",
) -> RunTrace:
    ev = EvidenceItem(
        id="1",
        source_type="wikipedia",
        title="Basel III",
        url="https://en.wikipedia.org/wiki/Basel_III",
        snippet=snippet,
        identifier="123456",
        published_date="2025-11-12",
    )
    step0 = StepTrace(
        step_index=0,
        reasoning="Look up Basel III on Wikipedia.",
        decision="call_tool",
        tool_call=ToolCallRequest(tool_name="wikipedia", arguments={"query": "Basel III", "max_results": 1}),
        tool_result=ToolResult(
            tool_name="wikipedia",
            canonical_key="query=basel iii|max=1",
            success=True,
            summary="Retrieved 1 Wikipedia article.",
            evidence=[ev],
            retries=0,
            latency_ms=12.5,
        ),
        latency_ms=15.0,
    )
    step1 = StepTrace(
        step_index=1,
        reasoning="Sufficient evidence retrieved.",
        decision="synthesize",
        latency_ms=3.0,
    )
    return RunTrace(
        run_id=run_id,
        query=query,
        mode="multi-step",
        provider="fake",
        model="fake-model",
        created_at=created_at,
        total_latency_ms=42.0,
        steps=[step0, step1],
        final_answer=final_answer,
        citation_verification=CitationVerification(
            total_citations=1,
            valid_citations=[1],
            invalid_citations=[],
            uncited_evidence_ids=[],
            grounded_ratio=1.0,
            warnings=[],
        ),
        status="completed",
        metadata={
            "out_of_scope": False,
            "evidence_count": 1,
            "final_confidence": 0.95,
            "security_warnings": [],
            "fallbacks_used": [],
            "retries_total": 0,
        },
    )


def test_trace_ui_html_is_offline_and_xss_safe(tmp_path: Path) -> None:
    traces_dir = tmp_path / "traces"
    sample_dir = tmp_path / "samples"
    traces_dir.mkdir()
    sample_dir.mkdir()

    with _running_trace_ui_server(traces_dir, sample_dir) as base_url:
        with httpx.Client(base_url=base_url, timeout=5.0) as client:
            resp = client.get("/")

    assert resp.status_code == 200
    assert "text/html" in resp.headers.get("content-type", "")
    assert resp.headers.get("x-content-type-options") == "nosniff"
    body = resp.text
    assert not re.search(
        r"<(?:script|link|img)\b[^>]*(?:src|href)\s*=\s*[\"']https?://",
        body,
        re.IGNORECASE,
    )
    assert "innerHTML" not in body


def test_trace_ui_health_and_merging_db_plus_sample_dedup(tmp_path: Path) -> None:
    traces_dir = tmp_path / "traces"
    sample_dir = tmp_path / "samples"
    traces_dir.mkdir()
    sample_dir.mkdir()

    store = TraceStore(traces_dir)
    db_only = _make_sample_trace("run_db_only", "2026-01-01T10:00:00+00:00", query="DB only query")
    overlap = _make_sample_trace("run_overlap", "2026-01-02T10:00:00+00:00", query="Overlap query")
    sample_only = _make_sample_trace("run_sample_only", "2026-01-03T10:00:00+00:00", query="Sample only query")

    store.save_trace(db_only)
    store.save_trace(overlap)
    (sample_dir / "overlap.json").write_text(
        json.dumps(overlap.to_dict(), indent=2),
        encoding="utf-8",
    )
    (sample_dir / "sample_only.json").write_text(
        json.dumps(sample_only.to_dict(), indent=2),
        encoding="utf-8",
    )

    with _running_trace_ui_server(traces_dir, sample_dir) as base_url:
        with httpx.Client(base_url=base_url, timeout=5.0) as client:
            health_resp = client.get("/api/health")
            traces_resp = client.get("/api/traces")

    assert health_resp.status_code == 200
    health = health_resp.json()
    assert health["status"] == "ok"
    assert health["trace_count"] == 3
    assert health["db_trace_count"] == 2
    assert health["sample_trace_count"] == 2

    assert traces_resp.status_code == 200
    items = traces_resp.json()
    assert [item["run_id"] for item in items] == ["run_sample_only", "run_overlap", "run_db_only"]
    origins = {item["run_id"]: item["source_origin"] for item in items}
    assert origins == {
        "run_sample_only": "sample",
        "run_overlap": "db+sample",
        "run_db_only": "db",
    }


def test_trace_ui_missing_traces_dir_serves_samples_without_creating_db(tmp_path: Path) -> None:
    missing_traces_dir = tmp_path / "does_not_exist"
    sample_dir = tmp_path / "samples"
    sample_dir.mkdir()

    sample_trace = _make_sample_trace("sample_001", "2026-02-01T12:00:00+00:00")
    (sample_dir / "sample_001.json").write_text(
        json.dumps(sample_trace.to_dict()),
        encoding="utf-8",
    )

    with _running_trace_ui_server(missing_traces_dir, sample_dir) as base_url:
        with httpx.Client(base_url=base_url, timeout=5.0) as client:
            health = client.get("/api/health").json()
            traces = client.get("/api/traces").json()
            detail = client.get("/api/traces/sample_001").json()

    assert not (missing_traces_dir / "traces.db").exists()
    assert health["status"] == "ok"
    assert health["trace_count"] == 1
    assert health["db_trace_count"] == 0
    assert health["sample_trace_count"] == 1
    assert len(traces) == 1
    assert traces[0]["source_origin"] == "sample"
    assert detail["run_id"] == "sample_001"
    assert detail["_ui_meta"]["source_origin"] == "sample"


def test_trace_ui_detail_404_and_path_traversal_blocked(tmp_path: Path) -> None:
    traces_dir = tmp_path / "traces"
    sample_dir = tmp_path / "samples"
    traces_dir.mkdir()
    sample_dir.mkdir()

    store = TraceStore(traces_dir)
    trace = _make_sample_trace("run_detail_123", "2026-03-01T09:00:00+00:00")
    store.save_trace(trace)

    with _running_trace_ui_server(traces_dir, sample_dir) as base_url:
        with httpx.Client(base_url=base_url, timeout=5.0) as client:
            ok_resp = client.get("/api/traces/run_detail_123")
            missing_resp = client.get("/api/traces/nonexistent_run_999")
            trav1 = client.get("/api/traces/../agent.py")
            trav2 = client.get("/api/traces/..%2FREADME.md")

    assert ok_resp.status_code == 200
    payload = ok_resp.json()
    assert payload["run_id"] == "run_detail_123"
    assert len(payload["steps"]) == 2
    assert "final_answer" in payload
    assert "metadata" in payload
    assert payload["citation_verification"]["grounded_ratio"] == 1.0
    assert payload["_ui_meta"]["source_origin"] == "db"

    assert missing_resp.status_code == 404
    assert trav1.status_code == 404
    assert trav2.status_code == 404


def test_trace_ui_xss_payload_in_trace_not_injected_into_html(tmp_path: Path) -> None:
    traces_dir = tmp_path / "traces"
    sample_dir = tmp_path / "samples"
    traces_dir.mkdir()
    sample_dir.mkdir()

    xss_script = "<script>alert('xss')</script>"
    xss_img = "<img src=x onerror=alert(1)>"

    store = TraceStore(traces_dir)
    xss_trace = _make_sample_trace(
        "run_xss_01",
        "2026-03-05T10:00:00+00:00",
        query=f"Explain Basel III {xss_script}",
        final_answer=f"## Answer\nBasel III {xss_img} [1].",
        snippet=f"Snippet {xss_script} {xss_img}",
    )
    store.save_trace(xss_trace)

    with _running_trace_ui_server(traces_dir, sample_dir) as base_url:
        with httpx.Client(base_url=base_url, timeout=5.0) as client:
            html_resp = client.get("/")
            json_resp = client.get("/api/traces/run_xss_01")

    assert html_resp.status_code == 200
    assert xss_script not in html_resp.text
    assert xss_img not in html_resp.text

    assert json_resp.status_code == 200
    assert "application/json" in json_resp.headers.get("content-type", "")
    data = json_resp.json()
    assert xss_script in data["query"]
    assert xss_img in data["final_answer"]


def test_trace_ui_cli_help_exits_zero() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [sys.executable, str(repo_root / "trace_ui.py"), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "--port" in proc.stdout
    assert "--traces-dir" in proc.stdout
    assert "--sample-dir" in proc.stdout

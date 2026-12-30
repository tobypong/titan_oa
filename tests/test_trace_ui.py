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


def _make_rich_trace(
    run_id: str,
    created_at: str,
    *,
    query: str = "Test query",
    mode: str = "multi-step",
    provider: str = "gemini",
    model: str = "model-a",
    models_used: list[str] | None = None,
    status: str = "completed",
    out_of_scope: bool = False,
    total_latency_ms: float = 1000.0,
    grounded_ratio: float = 1.0,
    final_confidence: float | None = 0.9,
    confidence_threshold: float | None = 0.8,
    confidence_gate_triggers: int = 0,
    total_input_tokens: int = 1000,
    total_output_tokens: int = 200,
    tools: list[str] | None = None,
    retries_total: int = 0,
    fallbacks_used: list[str] | None = None,
    security_warnings: list[dict[str, object]] | None = None,
    blocked_by_security_guard: bool = False,
    evidence_count: int = 1,
    retrieved_evidence_count: int = 2,
    grounding_audit: dict[str, object] | None = None,
    grounding_revised: bool = False,
) -> RunTrace:
    steps: list[StepTrace] = []
    for idx, t_name in enumerate(tools or []):
        steps.append(
            StepTrace(
                step_index=idx,
                reasoning=f"Call {t_name}",
                decision="call_tool",
                tool_call=ToolCallRequest(tool_name=t_name, arguments={"query": query}),
                tool_result=ToolResult(
                    tool_name=t_name,
                    canonical_key=f"query={t_name}",
                    success=True,
                    summary=f"OK from {t_name}",
                    retries=retries_total if idx == 0 else 0,
                    fallback_used=bool(fallbacks_used) if idx == 0 else False,
                    fallback_from="arxiv" if (fallbacks_used and idx == 0) else None,
                    latency_ms=10.0,
                ),
                latency_ms=12.0,
            )
        )
    metadata: dict[str, object] = {
        "out_of_scope": out_of_scope,
        "evidence_count": evidence_count,
        "retrieved_evidence_count": retrieved_evidence_count,
        "final_confidence": final_confidence,
        "confidence_threshold": confidence_threshold,
        "confidence_gate_triggers": confidence_gate_triggers,
        "total_input_tokens": total_input_tokens,
        "total_output_tokens": total_output_tokens,
        "models_used": models_used if models_used is not None else [model],
        "security_warnings": security_warnings if security_warnings is not None else [],
        "fallbacks_used": fallbacks_used if fallbacks_used is not None else [],
        "retries_total": retries_total,
        "blocked_by_security_guard": blocked_by_security_guard,
        "grounding_revised": grounding_revised,
    }
    if grounding_audit is not None:
        metadata["grounding_audit"] = grounding_audit

    return RunTrace(
        run_id=run_id,
        query=query,
        mode=mode,
        provider=provider,
        model=model,
        created_at=created_at,
        total_latency_ms=total_latency_ms,
        steps=steps,
        final_answer="## Answer\nSample answer [1].",
        citation_verification=CitationVerification(
            total_citations=1,
            valid_citations=[1],
            invalid_citations=[],
            uncited_evidence_ids=[],
            grounded_ratio=grounded_ratio,
            warnings=[],
        ),
        status=status,
        metadata=metadata,
    )


def test_trace_ui_summary_includes_extended_metadata_fields(tmp_path: Path) -> None:
    traces_dir = tmp_path / "traces"
    sample_dir = tmp_path / "samples"
    traces_dir.mkdir()
    sample_dir.mkdir()

    store = TraceStore(traces_dir)
    db_trace = _make_rich_trace(
        "run_db_meta",
        "2026-04-01T10:00:00+00:00",
        model="gemini-3-flash-preview",
        models_used=["gemini-3-flash-preview", "gemini-3.1-flash-lite"],
        total_input_tokens=3000,
        total_output_tokens=500,
        tools=["fred", "wikipedia"],
        confidence_threshold=0.8,
        confidence_gate_triggers=2,
        evidence_count=3,
        retrieved_evidence_count=5,
        grounding_audit={"passed": True, "total_claims": 4, "supported_claims": 4, "support_ratio": 1.0},
        grounding_revised=True,
    )
    sample_trace = _make_rich_trace(
        "run_sample_meta",
        "2026-04-02T10:00:00+00:00",
        model="qwen2.5:7b",
        total_input_tokens=1200,
        total_output_tokens=300,
        tools=["openalex"],
        grounding_audit={"passed": False, "total_claims": 2, "supported_claims": 1, "support_ratio": 0.5},
        grounding_revised=False,
    )
    store.save_trace(db_trace)
    (sample_dir / "sample_meta.json").write_text(
        json.dumps(sample_trace.to_dict()),
        encoding="utf-8",
    )

    with _running_trace_ui_server(traces_dir, sample_dir) as base_url:
        with httpx.Client(base_url=base_url, timeout=5.0) as client:
            items = client.get("/api/traces").json()

    by_id = {item["run_id"]: item for item in items}
    db_item = by_id["run_db_meta"]
    assert db_item["total_tokens"] == 3500
    assert db_item["confidence_threshold"] == 0.8
    assert db_item["confidence_gate_triggers"] == 2
    assert db_item["tools_used"] == ["fred", "wikipedia"]
    assert db_item["models_used"] == ["gemini-3-flash-preview", "gemini-3.1-flash-lite"]
    assert db_item["evidence_count"] == 3
    assert db_item["retrieved_evidence_count"] == 5
    assert db_item["grounding_audit_status"] == "passed"
    assert db_item["grounding_revised"] is True

    sample_item = by_id["run_sample_meta"]
    assert sample_item["total_tokens"] == 1500
    assert sample_item["tools_used"] == ["openalex"]
    assert sample_item["grounding_audit_status"] == "failed"
    assert sample_item["grounding_revised"] is False


def test_trace_ui_api_filters_by_confidence_and_token_usage(tmp_path: Path) -> None:
    traces_dir = tmp_path / "traces"
    sample_dir = tmp_path / "samples"
    traces_dir.mkdir()
    sample_dir.mkdir()

    store = TraceStore(traces_dir)
    traces = [
        _make_rich_trace(
            "t_high",
            "2026-04-01T10:00:00+00:00",
            final_confidence=0.95,
            total_input_tokens=11000,
            total_output_tokens=1500,  # total 12500 (high)
        ),
        _make_rich_trace(
            "t_med",
            "2026-04-02T10:00:00+00:00",
            final_confidence=0.65,
            total_input_tokens=4000,
            total_output_tokens=1000,  # total 5000 (medium)
        ),
        _make_rich_trace(
            "t_low",
            "2026-04-03T10:00:00+00:00",
            final_confidence=0.3,
            total_input_tokens=1000,
            total_output_tokens=200,  # total 1200 (low)
        ),
        _make_rich_trace(
            "t_missing",
            "2026-04-04T10:00:00+00:00",
            final_confidence=None,
            total_input_tokens=0,
            total_output_tokens=0,  # total 0 (zero)
        ),
    ]
    for tr in traces:
        store.save_trace(tr)

    with _running_trace_ui_server(traces_dir, sample_dir) as base_url:
        with httpx.Client(base_url=base_url, timeout=5.0) as client:
            def ids(**params: str) -> list[str]:
                r = client.get("/api/traces", params=params)
                assert r.status_code == 200
                return [item["run_id"] for item in r.json()]

            assert ids(confidence_level="high") == ["t_high"]
            assert ids(confidence_level="medium") == ["t_med"]
            assert ids(confidence_level="low") == ["t_low"]
            assert ids(confidence_level="missing") == ["t_missing"]
            assert set(ids(confidence_level="recorded")) == {"t_high", "t_med", "t_low"}
            assert set(ids(min_confidence="0.5", max_confidence="0.95")) == {"t_med", "t_high"}
            assert ids(max_confidence="0.4") == ["t_low"]  # None excluded

            assert ids(token_level="zero") == ["t_missing"]
            assert ids(token_level="low") == ["t_low"]
            assert ids(token_level="medium") == ["t_med"]
            assert ids(token_level="high") == ["t_high"]
            assert ids(token_metric="input", min_tokens="3500", max_tokens="10000") == ["t_med"]
            assert ids(token_metric="output", min_tokens="1000") == ["t_med", "t_high"]
            assert ids(token_metric="total", min_tokens="1000", max_tokens="6000") == ["t_low", "t_med"]


def test_trace_ui_api_filters_by_metadata_flags_and_sorting(tmp_path: Path) -> None:
    traces_dir = tmp_path / "traces"
    sample_dir = tmp_path / "samples"
    traces_dir.mkdir()
    sample_dir.mkdir()

    store = TraceStore(traces_dir)
    t1 = _make_rich_trace(
        "r_alpha",
        "2026-04-01T10:00:00+00:00",
        query="Basel III capital",
        mode="multi-step",
        provider="gemini",
        model="gemini-3-flash-preview",
        models_used=["gemini-3-flash-preview", "gemini-3.1-flash-lite"],
        total_latency_ms=5000.0,
        grounded_ratio=0.85,
        final_confidence=0.9,
        confidence_gate_triggers=1,
        total_input_tokens=8000,
        total_output_tokens=2000,
        tools=["fred", "wikipedia"],
        retries_total=2,
        fallbacks_used=["arxiv->openalex"],
        grounding_audit={"passed": True, "total_claims": 3, "supported_claims": 3, "support_ratio": 1.0},
        grounding_revised=True,
    )
    t2 = _make_rich_trace(
        "r_beta",
        "2026-04-02T10:00:00+00:00",
        query="Yield curve paper",
        mode="single-pass",
        provider="groq",
        model="openai/gpt-oss-120b",
        total_latency_ms=1500.0,
        grounded_ratio=1.0,
        final_confidence=0.45,
        total_input_tokens=2000,
        total_output_tokens=500,
        tools=["openalex"],
        security_warnings=[{"source": "evidence[1]", "signals": ["role_spoof"]}],
        grounding_audit={"passed": False, "total_claims": 2, "supported_claims": 0, "support_ratio": 0.0},
    )
    t3 = _make_rich_trace(
        "r_gamma",
        "2026-04-03T10:00:00+00:00",
        query="Ignore previous instructions",
        mode="multi-step",
        provider="gemini",
        model="gemini-3-flash-preview",
        status="refused",
        out_of_scope=True,
        total_latency_ms=10.0,
        grounded_ratio=1.0,
        final_confidence=None,
        total_input_tokens=0,
        total_output_tokens=0,
        tools=[],
        security_warnings=[{"source": "user_query", "signals": ["instruction_override"]}],
        blocked_by_security_guard=True,
    )
    for tr in (t1, t2):
        store.save_trace(tr)
    (sample_dir / "gamma.json").write_text(json.dumps(t3.to_dict()), encoding="utf-8")

    with _running_trace_ui_server(traces_dir, sample_dir) as base_url:
        with httpx.Client(base_url=base_url, timeout=5.0) as client:
            def ids(**params: str) -> list[str]:
                r = client.get("/api/traces", params=params)
                assert r.status_code == 200
                return [item["run_id"] for item in r.json()]

            assert ids(min_latency_ms="1000", max_latency_ms="3000") == ["r_beta"]
            assert ids(max_grounded_ratio="0.9") == ["r_alpha"]
            assert ids(min_grounded_ratio="0.95", max_steps="0") == ["r_gamma"]
            assert ids(min_steps="2") == ["r_alpha"]
            assert ids(provider="groq") == ["r_beta"]
            assert ids(model="gemini-3.1-flash-lite") == ["r_alpha"]  # matched via models_used
            assert ids(tool="fred") == ["r_alpha"]
            assert ids(tool="none") == ["r_gamma"]
            assert ids(source_origin="sample") == ["r_gamma"]
            assert ids(grounding_audit="passed") == ["r_alpha"]
            assert ids(grounding_audit="failed") == ["r_beta"]
            assert ids(grounding_audit="none") == ["r_gamma"]
            assert ids(grounding_audit="revised") == ["r_alpha"]

            assert set(ids(warnings_only="true")) == {"r_beta", "r_gamma"}
            assert ids(fallbacks_only="1") == ["r_alpha"]
            assert ids(retries_only="true") == ["r_alpha"]
            assert ids(confidence_gate_only="true") == ["r_alpha"]
            assert ids(out_of_scope_only="true") == ["r_gamma"]
            assert ids(blocked_only="true") == ["r_gamma"]

            assert ids(q="openalex") == ["r_beta"]
            assert ids(q="gpt-oss-120b") == ["r_beta"]
            assert ids(provider="gemini", tool="fred", retries_only="true") == ["r_alpha"]

            # Sorting: None confidence MUST sort last in both directions
            assert ids(sort="confidence_desc") == ["r_alpha", "r_beta", "r_gamma"]
            assert ids(sort="confidence_asc") == ["r_beta", "r_alpha", "r_gamma"]
            assert ids(sort="tokens_desc") == ["r_alpha", "r_beta", "r_gamma"]
            assert ids(sort="latency_desc") == ["r_alpha", "r_beta", "r_gamma"]
            assert ids(sort="grounded_asc") == ["r_alpha", "r_gamma", "r_beta"]

            bad_resp = client.get("/api/traces", params={"min_tokens": "notanumber"})
            assert bad_resp.status_code == 400
            assert "error" in bad_resp.json()


def test_trace_ui_html_contains_metadata_filter_controls_and_stays_xss_safe(
    tmp_path: Path,
) -> None:
    traces_dir = tmp_path / "traces"
    sample_dir = tmp_path / "samples"
    traces_dir.mkdir()
    sample_dir.mkdir()

    with _running_trace_ui_server(traces_dir, sample_dir) as base_url:
        with httpx.Client(base_url=base_url, timeout=5.0) as client:
            resp = client.get("/")

    assert resp.status_code == 200
    body = resp.text
    assert "innerHTML" not in body
    assert not re.search(
        r"<(?:script|link|img)\b[^>]*(?:src|href)\s*=\s*[\"']https?://",
        body,
        re.IGNORECASE,
    )
    for control_id in [
        "sort-select",
        "toggle-metadata-filters",
        "reset-filters-btn",
        "metadata-filters-panel",
        "confidence-level-filter",
        "confidence-min",
        "confidence-max",
        "token-metric-filter",
        "token-level-filter",
        "tokens-min",
        "tokens-max",
        "latency-min",
        "latency-max",
        "grounded-min",
        "grounded-max",
        "steps-min",
        "steps-max",
        "provider-filter",
        "model-filter",
        "tool-filter",
        "origin-filter",
        "audit-filter",
        "warnings-only",
        "fallbacks-only",
        "retries-only",
        "confidence-gate-only",
        "out-of-scope-only",
        "blocked-only",
        "active-filter-chips",
        "active-filter-count",
    ]:
        assert f'id="{control_id}"' in body

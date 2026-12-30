"""Stdlib-only Trace Visualizer Web UI backend and self-contained frontend."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import sqlite3
from typing import Any
from urllib.parse import unquote, urlparse

from research_agent.tracing import TraceStore

_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _is_safe_run_id(run_id: str) -> bool:
    if not run_id or "/" in run_id or "\\" in run_id or ".." in run_id:
        return False
    return bool(_SAFE_RUN_ID_RE.match(run_id))


def _sort_key_created_at(item: dict[str, Any]) -> tuple[float, str, str]:
    raw_ts = str(item.get("created_at") or "")
    run_id = str(item.get("run_id") or "")
    if raw_ts:
        try:
            normalized = raw_ts[:-1] + "+00:00" if raw_ts.endswith("Z") else raw_ts
            dt = datetime.fromisoformat(normalized)
            return (dt.timestamp(), raw_ts, run_id)
        except ValueError:
            pass
    return (0.0, raw_ts, run_id)


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or isinstance(value, bool):
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _safe_optional_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or isinstance(value, bool):
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _extract_fallbacks_from_steps(steps: list[Any]) -> list[str]:
    fallbacks: list[str] = []
    for step in steps:
        if not isinstance(step, dict):
            continue
        tr = step.get("tool_result")
        if not isinstance(tr, dict):
            continue
        if tr.get("fallback_used"):
            fb_from = str(tr.get("fallback_from") or "unknown")
            to_tool = str(tr.get("tool_name") or "unknown")
            fallbacks.append(f"{fb_from}->{to_tool}")
    return fallbacks


def _extract_retries_from_steps(steps: list[Any]) -> int:
    total = 0
    for step in steps:
        if not isinstance(step, dict):
            continue
        tr = step.get("tool_result")
        if isinstance(tr, dict):
            total += _safe_int(tr.get("retries"), 0)
    return total


def _summary_from_trace_dict(
    trace: dict[str, Any],
    *,
    source_origin: str,
) -> dict[str, Any]:
    metadata = trace.get("metadata") if isinstance(trace.get("metadata"), dict) else {}
    steps = trace.get("steps") if isinstance(trace.get("steps"), list) else []
    cv = (
        trace.get("citation_verification")
        if isinstance(trace.get("citation_verification"), dict)
        else {}
    )
    security_warnings = metadata.get("security_warnings")
    warning_count = len(security_warnings) if isinstance(security_warnings, list) else 0

    raw_fallbacks = metadata.get("fallbacks_used")
    if isinstance(raw_fallbacks, list) and raw_fallbacks:
        fallbacks_used = [str(item) for item in raw_fallbacks]
    else:
        fallbacks_used = _extract_fallbacks_from_steps(steps)

    retries_total = (
        _safe_int(metadata.get("retries_total"), 0)
        if "retries_total" in metadata
        else _extract_retries_from_steps(steps)
    )
    status = str(trace.get("status") or "unknown")
    out_of_scope = bool(metadata.get("out_of_scope") or status == "refused")

    return {
        "run_id": str(trace.get("run_id") or ""),
        "query": str(trace.get("query") or ""),
        "mode": str(trace.get("mode") or ""),
        "provider": str(trace.get("provider") or ""),
        "model": str(trace.get("model") or ""),
        "created_at": str(trace.get("created_at") or ""),
        "total_latency_ms": _safe_float(trace.get("total_latency_ms"), 0.0),
        "status": status,
        "out_of_scope": out_of_scope,
        "grounded_ratio": _safe_float(cv.get("grounded_ratio"), 1.0),
        "total_citations": _safe_int(cv.get("total_citations"), 0),
        "step_count": len(steps),
        "final_confidence": _safe_optional_float(metadata.get("final_confidence")),
        "security_warning_count": warning_count,
        "fallbacks_used": fallbacks_used,
        "retries_total": retries_total,
        "blocked_by_security_guard": bool(metadata.get("blocked_by_security_guard", False)),
        "total_input_tokens": _safe_int(metadata.get("total_input_tokens"), 0),
        "total_output_tokens": _safe_int(metadata.get("total_output_tokens"), 0),
        "source_origin": source_origin,
    }


class TraceRepository:
    """Loads, deduplicates, and serves run traces from TraceStore DB and sample JSON files."""

    def __init__(
        self,
        traces_dir: str | Path | None = "traces",
        sample_dir: str | Path | None = "outputs/sample_traces",
    ) -> None:
        self.traces_dir = Path(traces_dir) if traces_dir else None
        self.sample_dir = Path(sample_dir) if sample_dir else None

    def _load_db_entries(self) -> tuple[dict[str, dict[str, Any]], TraceStore | None]:
        if self.traces_dir is None:
            return {}, None

        db_path = self.traces_dir / "traces.db"
        if not db_path.is_file():
            return {}, None

        store = TraceStore(self.traces_dir)
        step_counts: dict[str, int] = {}
        fallback_rows: dict[str, list[str]] = {}
        retry_totals: dict[str, int] = {}
        run_count = 0

        with closing(store._connect()) as conn:
            count_row = conn.execute("SELECT COUNT(*) AS cnt FROM runs").fetchone()
            run_count = int(count_row["cnt"]) if count_row is not None else 0

            for row in conn.execute(
                "SELECT run_id, COUNT(*) AS cnt FROM steps GROUP BY run_id"
            ).fetchall():
                step_counts[str(row["run_id"])] = int(row["cnt"])

            for row in conn.execute(
                "SELECT run_id, tool_name, fallback_used, fallback_from, retries FROM tool_calls"
            ).fetchall():
                rid = str(row["run_id"])
                retry_totals[rid] = retry_totals.get(rid, 0) + _safe_int(row["retries"], 0)
                if row["fallback_used"]:
                    fb_from = str(row["fallback_from"] or "unknown")
                    to_tool = str(row["tool_name"] or "unknown")
                    fallback_rows.setdefault(rid, []).append(f"{fb_from}->{to_tool}")

        summaries: dict[str, dict[str, Any]] = {}
        for item in store.list_traces(limit=max(1000, run_count + 10)):
            run_id = str(item.get("run_id") or "").strip()
            if not _is_safe_run_id(run_id):
                continue
            metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
            security_warnings = metadata.get("security_warnings")
            warning_count = len(security_warnings) if isinstance(security_warnings, list) else 0
            raw_fallbacks = metadata.get("fallbacks_used")
            if isinstance(raw_fallbacks, list) and raw_fallbacks:
                fallbacks_used = [str(fb) for fb in raw_fallbacks]
            else:
                fallbacks_used = fallback_rows.get(run_id, [])

            retries_total = (
                _safe_int(metadata.get("retries_total"), 0)
                if "retries_total" in metadata
                else retry_totals.get(run_id, 0)
            )
            status = str(item.get("status") or "unknown")
            out_of_scope = bool(item.get("out_of_scope") or status == "refused")

            summaries[run_id] = {
                "run_id": run_id,
                "query": str(item.get("query") or ""),
                "mode": str(item.get("mode") or ""),
                "provider": str(item.get("provider") or ""),
                "model": str(item.get("model") or ""),
                "created_at": str(item.get("created_at") or ""),
                "total_latency_ms": _safe_float(item.get("total_latency_ms"), 0.0),
                "status": status,
                "out_of_scope": out_of_scope,
                "grounded_ratio": _safe_float(item.get("grounded_ratio"), 1.0),
                "total_citations": _safe_int(item.get("total_citations"), 0),
                "step_count": step_counts.get(run_id, 0),
                "final_confidence": _safe_optional_float(metadata.get("final_confidence")),
                "security_warning_count": warning_count,
                "fallbacks_used": fallbacks_used,
                "retries_total": retries_total,
                "blocked_by_security_guard": bool(
                    metadata.get("blocked_by_security_guard", False)
                ),
                "total_input_tokens": _safe_int(metadata.get("total_input_tokens"), 0),
                "total_output_tokens": _safe_int(metadata.get("total_output_tokens"), 0),
                "source_origin": "db",
            }
        return summaries, store

    def _load_sample_entries(self) -> dict[str, tuple[dict[str, Any], Path]]:
        if self.sample_dir is None or not self.sample_dir.is_dir():
            return {}

        samples: dict[str, tuple[dict[str, Any], Path]] = {}
        for json_path in sorted(self.sample_dir.glob("*.json")):
            if not json_path.is_file():
                continue
            try:
                data = json.loads(json_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            run_id = str(data.get("run_id") or "").strip()
            if not _is_safe_run_id(run_id):
                continue
            samples[run_id] = (data, json_path)
        return samples

    def _collect_index(
        self,
    ) -> tuple[
        list[dict[str, Any]],
        dict[str, dict[str, Any]],
        TraceStore | None,
        dict[str, tuple[dict[str, Any], Path]],
        dict[str, int],
    ]:
        try:
            db_summaries, store = self._load_db_entries()
        except (OSError, sqlite3.Error):
            db_summaries, store = {}, None

        sample_entries = self._load_sample_entries()

        merged: dict[str, dict[str, Any]] = {}
        for run_id, summary in db_summaries.items():
            merged[run_id] = summary

        for run_id, (sample_trace, _path) in sample_entries.items():
            if run_id in merged:
                merged[run_id]["source_origin"] = "db+sample"
            else:
                merged[run_id] = _summary_from_trace_dict(
                    sample_trace,
                    source_origin="sample",
                )

        ordered = sorted(merged.values(), key=_sort_key_created_at, reverse=True)
        counts = {
            "total": len(ordered),
            "db": len(db_summaries),
            "sample": len(sample_entries),
        }
        return ordered, merged, store, sample_entries, counts

    def list_traces(self) -> list[dict[str, Any]]:
        ordered, _, _, _, _ = self._collect_index()
        return ordered

    def health(self) -> dict[str, Any]:
        ordered, _, _, _, counts = self._collect_index()
        return {
            "status": "ok",
            "trace_count": len(ordered),
            "db_trace_count": counts["db"],
            "sample_trace_count": counts["sample"],
            "traces_dir": str(self.traces_dir) if self.traces_dir is not None else None,
            "sample_dir": str(self.sample_dir) if self.sample_dir is not None else None,
        }

    def get_trace(self, run_id: str) -> dict[str, Any] | None:
        clean_id = (run_id or "").strip()
        if not _is_safe_run_id(clean_id):
            return None

        _, merged, store, sample_entries, _ = self._collect_index()
        summary = merged.get(clean_id)
        if summary is None:
            return None

        origin = summary["source_origin"]
        trace_dict: dict[str, Any] | None = None

        if origin in {"db", "db+sample"} and store is not None:
            trace_dict = store.get_trace(clean_id)

        sample_entry = sample_entries.get(clean_id)
        sample_filename: str | None = None
        if sample_entry is not None:
            sample_trace, sample_path = sample_entry
            sample_filename = sample_path.name
            if trace_dict is None:
                trace_dict = sample_trace
            elif origin == "db+sample":
                # Prefer sample JSON if DB fell back to SQLite without evidence items
                db_has_ev = any(
                    isinstance(st, dict)
                    and isinstance(st.get("tool_result"), dict)
                    and bool(st["tool_result"].get("evidence"))
                    for st in (trace_dict.get("steps") or [])
                )
                sample_has_ev = any(
                    isinstance(st, dict)
                    and isinstance(st.get("tool_result"), dict)
                    and bool(st["tool_result"].get("evidence"))
                    for st in (sample_trace.get("steps") or [])
                )
                if not db_has_ev and sample_has_ev:
                    trace_dict = sample_trace

        if trace_dict is None:
            return None

        payload = dict(trace_dict)
        payload["_ui_meta"] = {
            "source_origin": origin,
            "sample_file": sample_filename,
            "summary": summary,
        }
        return payload


_HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Research Agent Trace Visualizer</title>
  <style>
    :root {
      --bg: #f1f5f9;
      --surface: #ffffff;
      --surface-alt: #f8fafc;
      --border: #e2e8f0;
      --border-strong: #cbd5e1;
      --text: #0f172a;
      --text-muted: #475569;
      --text-faint: #64748b;
      --accent: #2563eb;
      --accent-soft: #dbeafe;
      --accent-text: #1e40af;
      --ok-bg: #dcfce7;
      --ok-text: #166534;
      --ok-border: #86efac;
      --warn-bg: #fef3c7;
      --warn-text: #92400e;
      --warn-border: #fcd34d;
      --err-bg: #fee2e2;
      --err-text: #991b1b;
      --err-border: #fca5a5;
      --purple-bg: #f3e8ff;
      --purple-text: #6b21a8;
      --purple-border: #d8b4fe;
      --slate-bg: #e2e8f0;
      --slate-text: #334155;
      --code-bg: #0f172a;
      --code-text: #e2e8f0;
      --shadow-sm: 0 1px 2px rgba(15, 23, 42, 0.05);
      --radius: 10px;
      --font-sans: system-ui, -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      --font-mono: ui-monospace, "Cascadia Code", Consolas, "Liberation Mono", Menlo, monospace;
    }

    * { box-sizing: border-box; }
    html, body {
      margin: 0;
      padding: 0;
      height: 100%;
      background: var(--bg);
      color: var(--text);
      font-family: var(--font-sans);
      font-size: 14px;
      line-height: 1.5;
    }

    .app-shell {
      display: flex;
      flex-direction: column;
      height: 100vh;
    }

    .topbar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 10px 18px;
      background: #0f172a;
      color: #f8fafc;
      border-bottom: 1px solid #1e293b;
      flex-shrink: 0;
    }

    .topbar-brand {
      display: flex;
      align-items: center;
      gap: 10px;
      font-weight: 700;
      font-size: 15px;
      letter-spacing: -0.01em;
    }

    .brand-dot {
      width: 10px;
      height: 10px;
      border-radius: 999px;
      background: #38bdf8;
      display: inline-block;
    }

    .topbar-meta {
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
      font-size: 12px;
      color: #cbd5e1;
    }

    .btn {
      appearance: none;
      border: 1px solid var(--border-strong);
      background: var(--surface);
      color: var(--text);
      border-radius: 7px;
      padding: 5px 11px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
      transition: background 0.12s ease, border-color 0.12s ease;
    }
    .btn:hover { background: var(--surface-alt); border-color: #94a3b8; }
    .btn-dark {
      background: #1e293b;
      color: #f8fafc;
      border-color: #334155;
    }
    .btn-dark:hover { background: #334155; border-color: #475569; }
    .btn-active {
      background: var(--accent);
      color: #ffffff;
      border-color: var(--accent);
    }
    .btn-active:hover {
      background: #1d4ed8;
      border-color: #1d4ed8;
    }

    .workspace {
      display: grid;
      grid-template-columns: 360px 1fr;
      flex: 1;
      min-height: 0;
    }

    .sidebar {
      display: flex;
      flex-direction: column;
      background: var(--surface);
      border-right: 1px solid var(--border);
      min-height: 0;
    }

    .sidebar-controls {
      padding: 12px;
      border-bottom: 1px solid var(--border);
      display: flex;
      flex-direction: column;
      gap: 8px;
      background: var(--surface-alt);
    }

    .search-input, .select-input {
      width: 100%;
      padding: 7px 10px;
      border: 1px solid var(--border-strong);
      border-radius: 7px;
      background: var(--surface);
      color: var(--text);
      font-size: 13px;
      font-family: var(--font-sans);
    }
    .search-input:focus, .select-input:focus {
      outline: 2px solid var(--accent-soft);
      border-color: var(--accent);
    }

    .filter-row {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 8px;
    }

    .filter-toggles {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      font-size: 12px;
      color: var(--text-muted);
    }

    .checkbox-label {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      cursor: pointer;
      user-select: none;
    }

    .run-list {
      flex: 1;
      overflow-y: auto;
      padding: 8px;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }

    .run-item {
      text-align: left;
      width: 100%;
      border: 1px solid var(--border);
      background: var(--surface);
      border-radius: 9px;
      padding: 10px 11px;
      cursor: pointer;
      display: flex;
      flex-direction: column;
      gap: 6px;
      transition: border-color 0.12s ease, background 0.12s ease, box-shadow 0.12s ease;
    }
    .run-item:hover {
      border-color: #93c5fd;
      background: #f8fafc;
    }
    .run-item.selected {
      border-color: var(--accent);
      background: #eff6ff;
      box-shadow: 0 0 0 1px var(--accent);
    }

    .run-item-top {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      flex-wrap: wrap;
    }

    .run-id-pill {
      font-family: var(--font-mono);
      font-size: 11px;
      font-weight: 600;
      color: var(--text-muted);
      background: var(--surface-alt);
      border: 1px solid var(--border);
      border-radius: 5px;
      padding: 1px 6px;
    }

    .run-query {
      font-size: 13px;
      font-weight: 600;
      color: var(--text);
      display: -webkit-box;
      -webkit-line-clamp: 2;
      -webkit-box-orient: vertical;
      overflow: hidden;
      word-break: break-word;
    }

    .run-item-badges {
      display: flex;
      flex-wrap: wrap;
      gap: 5px;
      align-items: center;
    }

    .badge {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      font-size: 11px;
      font-weight: 600;
      padding: 2px 7px;
      border-radius: 999px;
      border: 1px solid transparent;
      white-space: nowrap;
    }
    .badge-ok { background: var(--ok-bg); color: var(--ok-text); border-color: var(--ok-border); }
    .badge-warn { background: var(--warn-bg); color: var(--warn-text); border-color: var(--warn-border); }
    .badge-err { background: var(--err-bg); color: var(--err-text); border-color: var(--err-border); }
    .badge-info { background: var(--accent-soft); color: var(--accent-text); border-color: #93c5fd; }
    .badge-purple { background: var(--purple-bg); color: var(--purple-text); border-color: var(--purple-border); }
    .badge-slate { background: var(--slate-bg); color: var(--slate-text); border-color: #cbd5e1; }

    .main-pane {
      overflow-y: auto;
      padding: 18px 22px 48px 22px;
      display: flex;
      flex-direction: column;
      gap: 16px;
      min-width: 0;
    }

    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 16px 18px;
      box-shadow: var(--shadow-sm);
    }

    .section-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
      margin-bottom: 12px;
    }

    .section-title {
      margin: 0;
      font-size: 15px;
      font-weight: 700;
      color: var(--text);
    }

    .banner {
      border-radius: var(--radius);
      padding: 12px 15px;
      border: 1px solid;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .banner-danger {
      background: var(--err-bg);
      border-color: var(--err-border);
      color: var(--err-text);
    }
    .banner-warn {
      background: var(--warn-bg);
      border-color: var(--warn-border);
      color: var(--warn-text);
    }
    .banner-title {
      font-weight: 700;
      font-size: 13px;
    }
    .banner-list {
      margin: 0;
      padding-left: 18px;
      font-size: 12.5px;
    }

    .overview-query {
      margin: 6px 0 10px 0;
      font-size: 18px;
      font-weight: 700;
      line-height: 1.35;
      color: var(--text);
      word-break: break-word;
    }

    .overview-meta-row {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      font-size: 12px;
      color: var(--text-muted);
    }

    .metrics-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(175px, 1fr));
      gap: 10px;
      margin-top: 14px;
    }

    .metric-box {
      background: var(--surface-alt);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 10px 12px;
      display: flex;
      flex-direction: column;
      gap: 3px;
    }
    .metric-label {
      font-size: 11px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.03em;
      color: var(--text-faint);
    }
    .metric-value {
      font-size: 14px;
      font-weight: 700;
      color: var(--text);
      word-break: break-word;
    }
    .metric-sub {
      font-size: 11.5px;
      color: var(--text-muted);
      word-break: break-word;
    }

    .jump-nav {
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
    }

    .timeline {
      position: relative;
      display: flex;
      flex-direction: column;
      gap: 14px;
      padding-left: 20px;
      border-left: 2px solid var(--border-strong);
      margin-left: 8px;
    }

    .step-card {
      position: relative;
      background: var(--surface-alt);
      border: 1px solid var(--border);
      border-radius: 9px;
      padding: 12px 14px;
      display: flex;
      flex-direction: column;
      gap: 9px;
    }

    .step-card::before {
      content: "";
      position: absolute;
      left: -27px;
      top: 16px;
      width: 12px;
      height: 12px;
      border-radius: 999px;
      background: var(--accent);
      border: 2px solid var(--surface);
      box-shadow: 0 0 0 1px var(--border-strong);
    }
    .step-card.decision-synthesize::before { background: #16a34a; }
    .step-card.decision-refuse::before { background: #dc2626; }
    .step-card.decision-duplicate_blocked::before { background: #d97706; }
    .step-card.decision-confidence_gate_continue::before { background: #9333ea; }

    .step-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      flex-wrap: wrap;
    }

    .step-header-left {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }

    .step-index-label {
      font-family: var(--font-mono);
      font-weight: 700;
      font-size: 12px;
      color: var(--text);
    }

    .reasoning-box {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 7px;
      padding: 9px 11px;
      font-size: 13px;
      color: var(--text);
      white-space: pre-wrap;
      word-break: break-word;
    }

    .tool-box {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 7px;
      padding: 10px 12px;
      display: flex;
      flex-direction: column;
      gap: 7px;
    }

    .tool-flow-row {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      font-size: 12.5px;
    }

    .mono {
      font-family: var(--font-mono);
      font-size: 12px;
    }

    .args-pre, .raw-json-pre {
      margin: 0;
      background: var(--code-bg);
      color: var(--code-text);
      border-radius: 7px;
      padding: 10px 12px;
      font-family: var(--font-mono);
      font-size: 12px;
      line-height: 1.45;
      overflow-x: auto;
      white-space: pre-wrap;
      word-break: break-word;
      max-height: 440px;
      overflow-y: auto;
    }

    .step-evidence-list {
      display: flex;
      flex-direction: column;
      gap: 8px;
    }

    .evidence-card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 10px 12px;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .evidence-card.has-injection {
      border-color: var(--err-border);
      background: #fff5f5;
    }

    .evidence-top {
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 8px;
      flex-wrap: wrap;
    }

    .evidence-title-row {
      display: flex;
      align-items: center;
      gap: 7px;
      flex-wrap: wrap;
      font-weight: 600;
      font-size: 13px;
    }

    .evidence-meta {
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
      font-size: 12px;
      color: var(--text-muted);
    }

    .evidence-snippet {
      font-size: 12.5px;
      color: var(--text-muted);
      white-space: pre-wrap;
      word-break: break-word;
      background: var(--surface-alt);
      border-radius: 6px;
      padding: 7px 9px;
      border: 1px solid var(--border);
    }

    .evidence-filter-bar {
      display: flex;
      gap: 6px;
      flex-wrap: wrap;
      margin-bottom: 12px;
    }

    .answer-sections {
      display: flex;
      flex-direction: column;
      gap: 14px;
    }

    .answer-section-block {
      background: var(--surface-alt);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 12px 14px;
    }
    .answer-section-block h3 {
      margin: 0 0 8px 0;
      font-size: 14px;
      font-weight: 700;
      color: var(--accent-text);
      border-bottom: 1px solid var(--border);
      padding-bottom: 5px;
    }
    .answer-section-block p {
      margin: 0 0 8px 0;
      word-break: break-word;
    }
    .answer-section-block p:last-child { margin-bottom: 0; }
    .answer-section-block ul, .answer-section-block ol {
      margin: 4px 0 8px 0;
      padding-left: 20px;
    }
    .answer-section-block li {
      margin-bottom: 4px;
      word-break: break-word;
    }

    .cite-pill {
      display: inline-block;
      font-family: var(--font-mono);
      font-size: 11px;
      font-weight: 700;
      background: var(--accent-soft);
      color: var(--accent-text);
      border: 1px solid #93c5fd;
      border-radius: 5px;
      padding: 0 5px;
      margin: 0 1px;
    }

    .inline-code {
      font-family: var(--font-mono);
      font-size: 12px;
      background: var(--slate-bg);
      padding: 1px 5px;
      border-radius: 4px;
    }

    a {
      color: var(--accent);
      text-decoration: none;
      word-break: break-all;
    }
    a:hover { text-decoration: underline; }

    details > summary {
      cursor: pointer;
      font-size: 12px;
      font-weight: 600;
      color: var(--text-muted);
      user-select: none;
    }
    details > summary:hover { color: var(--text); }

    .empty-state {
      text-align: center;
      padding: 40px 20px;
      color: var(--text-faint);
      font-size: 13.5px;
    }

    .citation-box {
      margin-top: 12px;
      padding: 10px 12px;
      border-radius: 8px;
      background: var(--surface-alt);
      border: 1px solid var(--border);
      display: flex;
      flex-direction: column;
      gap: 6px;
      font-size: 12.5px;
    }

    @media (max-width: 920px) {
      .workspace {
        grid-template-columns: 1fr;
        grid-template-rows: 300px 1fr;
      }
      .sidebar {
        border-right: none;
        border-bottom: 1px solid var(--border);
      }
    }
  </style>
</head>
<body>
  <div class="app-shell">
    <header class="topbar">
      <div class="topbar-brand">
        <span class="brand-dot" aria-hidden="true"></span>
        <span>Research Agent Trace Visualizer</span>
      </div>
      <div class="topbar-meta">
        <span id="health-summary">Loading traces...</span>
        <button id="refresh-btn" type="button" class="btn btn-dark">Refresh</button>
      </div>
    </header>

    <div class="workspace">
      <aside class="sidebar" aria-label="Trace run list">
        <div class="sidebar-controls">
          <input
            id="search-input"
            class="search-input"
            type="search"
            placeholder="Search by query or run_id..."
            aria-label="Search traces"
          >
          <div class="filter-row">
            <select id="status-filter" class="select-input" aria-label="Filter by status">
              <option value="all">All statuses</option>
              <option value="completed">completed</option>
              <option value="refused">refused</option>
              <option value="max_steps_reached">max_steps_reached</option>
              <option value="failed">failed</option>
            </select>
            <select id="mode-filter" class="select-input" aria-label="Filter by mode">
              <option value="all">All modes</option>
              <option value="multi-step">multi-step</option>
              <option value="single-pass">single-pass</option>
            </select>
          </div>
          <div class="filter-toggles">
            <label class="checkbox-label">
              <input id="warnings-only" type="checkbox">
              <span>Warnings only</span>
            </label>
            <label class="checkbox-label">
              <input id="fallbacks-only" type="checkbox">
              <span>Fallbacks only</span>
            </label>
            <span id="sidebar-count">0 shown</span>
          </div>
        </div>
        <div id="run-list" class="run-list"></div>
      </aside>

      <main id="main-pane" class="main-pane">
        <div class="card empty-state">Select a trace from the sidebar to inspect its execution timeline, evidence filtering, and citations.</div>
      </main>
    </div>
  </div>

  <script>
    (function () {
      "use strict";

      const state = {
        allTraces: [],
        selectedRunId: null,
        selectedTrace: null,
        evidenceFilter: "all",
        answerViewMode: "formatted",
        showRawTraceJson: false
      };

      const els = {
        healthSummary: document.getElementById("health-summary"),
        refreshBtn: document.getElementById("refresh-btn"),
        searchInput: document.getElementById("search-input"),
        statusFilter: document.getElementById("status-filter"),
        modeFilter: document.getElementById("mode-filter"),
        warningsOnly: document.getElementById("warnings-only"),
        fallbacksOnly: document.getElementById("fallbacks-only"),
        sidebarCount: document.getElementById("sidebar-count"),
        runList: document.getElementById("run-list"),
        mainPane: document.getElementById("main-pane")
      };

      function el(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null) {
          node.textContent = String(text);
        }
        return node;
      }

      function isSafeHttpUrl(rawUrl) {
        if (typeof rawUrl !== "string") return false;
        const trimmed = rawUrl.trim();
        return /^https?:\/\//i.test(trimmed);
      }

      function makeSafeLink(rawUrl, label) {
        const trimmed = typeof rawUrl === "string" ? rawUrl.trim() : "";
        if (isSafeHttpUrl(trimmed)) {
          const a = document.createElement("a");
          a.href = trimmed;
          a.target = "_blank";
          a.rel = "noopener noreferrer";
          a.textContent = label || trimmed;
          return a;
        }
        return el("span", "mono", label || trimmed || "(no URL)");
      }

      function formatLatency(ms) {
        const num = Number(ms);
        if (!Number.isFinite(num)) return "0 ms";
        if (num >= 1000) return (num / 1000).toFixed(2) + " s (" + Math.round(num) + " ms)";
        return num.toFixed(1) + " ms";
      }

      function formatShortLatency(ms) {
        const num = Number(ms);
        if (!Number.isFinite(num)) return "0ms";
        if (num >= 1000) return (num / 1000).toFixed(1) + "s";
        return Math.round(num) + "ms";
      }

      function formatTimestamp(iso) {
        if (!iso) return "n/a";
        const d = new Date(iso);
        if (Number.isNaN(d.getTime())) return String(iso);
        return d.toISOString().replace("T", " ").slice(0, 19) + " UTC";
      }

      function statusBadgeClass(status) {
        switch (status) {
          case "completed": return "badge badge-ok";
          case "refused": return "badge badge-warn";
          case "max_steps_reached": return "badge badge-warn";
          case "failed": return "badge badge-err";
          default: return "badge badge-slate";
        }
      }

      function decisionBadgeClass(decision) {
        switch (decision) {
          case "call_tool": return "badge badge-info";
          case "synthesize": return "badge badge-ok";
          case "refuse": return "badge badge-err";
          case "duplicate_blocked": return "badge badge-warn";
          case "confidence_gate_continue": return "badge badge-purple";
          default: return "badge badge-slate";
        }
      }

      function groundedBadgeClass(ratio) {
        const val = Number(ratio);
        if (!Number.isFinite(val)) return "badge badge-slate";
        if (val >= 0.99) return "badge badge-ok";
        if (val >= 0.7) return "badge badge-warn";
        return "badge badge-err";
      }

      function normalizeUrlKey(url) {
        if (typeof url !== "string") return "";
        return url.trim().replace(/[.,;:!?"']+$/, "").replace(/\/+$/, "").toLowerCase();
      }

      function evidenceDedupKey(item) {
        const u = normalizeUrlKey(item && item.url);
        if (u) return "url:" + u;
        const st = String((item && item.source_type) || "").trim().toLowerCase();
        const ident = String((item && item.identifier) || "").trim().toLowerCase();
        if (ident) return "id:" + st + ":" + ident;
        const title = String((item && item.title) || "").trim().toLowerCase().replace(/\s+/g, " ");
        return "title:" + st + ":" + title;
      }

      function appendInlineFormattedText(parent, text) {
        const src = String(text || "");
        const tokenRe = /(\*\*[^*]+\*\*|`[^`]+`|\[\d{1,2}(?:\s*,\s*\d{1,2})*\](?!\()|https?:\/\/[^\s<>"')]+(?:\([^\s<>"')]*\))?)/g;
        let lastIndex = 0;
        let match;
        while ((match = tokenRe.exec(src)) !== null) {
          if (match.index > lastIndex) {
            parent.appendChild(document.createTextNode(src.slice(lastIndex, match.index)));
          }
          const tok = match[0];
          if (tok.startsWith("**") && tok.endsWith("**") && tok.length > 4) {
            parent.appendChild(el("strong", "", tok.slice(2, -2)));
          } else if (tok.startsWith("`") && tok.endsWith("`") && tok.length > 2) {
            parent.appendChild(el("code", "inline-code", tok.slice(1, -1)));
          } else if (tok.startsWith("[") && tok.endsWith("]")) {
            parent.appendChild(el("span", "cite-pill", tok));
          } else if (isSafeHttpUrl(tok)) {
            parent.appendChild(makeSafeLink(tok, tok));
          } else {
            parent.appendChild(document.createTextNode(tok));
          }
          lastIndex = tokenRe.lastIndex;
        }
        if (lastIndex < src.length) {
          parent.appendChild(document.createTextNode(src.slice(lastIndex)));
        }
      }

      function renderMarkdownBodyInto(container, bodyText) {
        const lines = String(bodyText || "").split(/\r?\n/);
        let listNode = null;
        let listTag = null;
        let paraLines = [];

        function flushPara() {
          if (paraLines.length === 0) return;
          const p = document.createElement("p");
          appendInlineFormattedText(p, paraLines.join(" "));
          container.appendChild(p);
          paraLines = [];
        }

        function flushList() {
          if (listNode) {
            container.appendChild(listNode);
            listNode = null;
            listTag = null;
          }
        }

        for (const rawLine of lines) {
          const trimmed = rawLine.trim();
          if (!trimmed) {
            flushPara();
            flushList();
            continue;
          }

          const h3Match = /^###\s+(.+)$/.exec(trimmed);
          if (h3Match) {
            flushPara();
            flushList();
            const h4 = document.createElement("h4");
            h4.style.margin = "8px 0 4px 0";
            h4.style.fontSize = "13px";
            appendInlineFormattedText(h4, h3Match[1]);
            container.appendChild(h4);
            continue;
          }

          const ulMatch = /^[-*]\s+(.+)$/.exec(trimmed);
          if (ulMatch) {
            flushPara();
            if (listTag !== "ul") {
              flushList();
              listTag = "ul";
              listNode = document.createElement("ul");
            }
            const li = document.createElement("li");
            appendInlineFormattedText(li, ulMatch[1]);
            listNode.appendChild(li);
            continue;
          }

          const olMatch = /^\d+\.\s+(.+)$/.exec(trimmed);
          if (olMatch) {
            flushPara();
            if (listTag !== "ol") {
              flushList();
              listTag = "ol";
              listNode = document.createElement("ol");
            }
            const li = document.createElement("li");
            appendInlineFormattedText(li, olMatch[1]);
            listNode.appendChild(li);
            continue;
          }

          flushList();
          paraLines.push(trimmed);
        }
        flushPara();
        flushList();
      }

      function renderAnswerSections(container, answerText) {
        const text = String(answerText || "").trim();
        if (!text) {
          container.appendChild(el("div", "empty-state", "No final answer recorded for this trace."));
          return;
        }

        const lines = text.split(/\r?\n/);
        const sections = [];
        let currentTitle = null;
        let currentLines = [];

        for (const line of lines) {
          const h2Match = /^##\s+(.+?)\s*$/.exec(line);
          if (h2Match) {
            if (currentTitle !== null || currentLines.some((l) => l.trim())) {
              sections.push({ title: currentTitle || "Response", body: currentLines.join("\n") });
            }
            currentTitle = h2Match[1];
            currentLines = [];
          } else {
            currentLines.push(line);
          }
        }
        if (currentTitle !== null || currentLines.some((l) => l.trim())) {
          sections.push({ title: currentTitle || "Response", body: currentLines.join("\n") });
        }

        const wrap = el("div", "answer-sections");
        for (const sec of sections) {
          const block = el("div", "answer-section-block");
          block.appendChild(el("h3", "", sec.title));
          renderMarkdownBodyInto(block, sec.body);
          wrap.appendChild(block);
        }
        container.appendChild(wrap);
      }

      function renderSidebar() {
        const q = els.searchInput.value.trim().toLowerCase();
        const statusVal = els.statusFilter.value;
        const modeVal = els.modeFilter.value;
        const warnOnly = els.warningsOnly.checked;
        const fbOnly = els.fallbacksOnly.checked;

        const filtered = state.allTraces.filter((item) => {
          if (statusVal !== "all" && item.status !== statusVal) return false;
          if (modeVal !== "all" && item.mode !== modeVal) return false;
          if (warnOnly && !(Number(item.security_warning_count) > 0 || item.blocked_by_security_guard)) return false;
          if (fbOnly && !(Array.isArray(item.fallbacks_used) && item.fallbacks_used.length > 0)) return false;
          if (q) {
            const hay = (String(item.run_id || "") + " " + String(item.query || "")).toLowerCase();
            if (!hay.includes(q)) return false;
          }
          return true;
        });

        els.sidebarCount.textContent = filtered.length + " / " + state.allTraces.length + " shown";
        els.runList.replaceChildren();

        if (filtered.length === 0) {
          els.runList.appendChild(el("div", "empty-state", "No traces match the current filters."));
          return;
        }

        for (const item of filtered) {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "run-item" + (item.run_id === state.selectedRunId ? " selected" : "");
          btn.addEventListener("click", function () {
            selectTrace(item.run_id);
          });

          const top = el("div", "run-item-top");
          const leftTop = el("div", "run-item-badges");
          leftTop.appendChild(el("span", "run-id-pill", item.run_id));
          leftTop.appendChild(el("span", "badge badge-slate", item.source_origin || "db"));
          top.appendChild(leftTop);
          top.appendChild(el("span", statusBadgeClass(item.status), item.status));
          btn.appendChild(top);

          btn.appendChild(el("div", "run-query", item.query || "(empty query)"));

          const badges = el("div", "run-item-badges");
          badges.appendChild(el("span", "badge badge-info", item.mode || "unknown"));
          badges.appendChild(el("span", "badge badge-slate", String(item.step_count || 0) + " steps"));
          const ratioPct = Math.round((Number(item.grounded_ratio) || 0) * 100);
          badges.appendChild(el("span", groundedBadgeClass(item.grounded_ratio), ratioPct + "% grounded"));
          badges.appendChild(el("span", "badge badge-slate", formatShortLatency(item.total_latency_ms)));

          if (Number(item.security_warning_count) > 0 || item.blocked_by_security_guard) {
            const wCount = Number(item.security_warning_count) || 1;
            badges.appendChild(el("span", "badge badge-err", "Warning (" + wCount + ")"));
          }
          if (Array.isArray(item.fallbacks_used) && item.fallbacks_used.length > 0) {
            badges.appendChild(el("span", "badge badge-warn", "Fallback x" + item.fallbacks_used.length));
          }
          btn.appendChild(badges);

          els.runList.appendChild(btn);
        }
      }

      function collectMasterEvidence(trace) {
        const metadata = (trace && trace.metadata) || {};
        const cv = (trace && trace.citation_verification) || {};
        const usedSet = new Set(Array.isArray(metadata.used_evidence_ids) ? metadata.used_evidence_ids.map(String) : []);
        const prePrunedSet = new Set(Array.isArray(metadata.pruned_pre_synthesis_ids) ? metadata.pruned_pre_synthesis_ids.map(String) : []);
        const filteredOutSet = new Set(Array.isArray(metadata.filtered_out_evidence_ids) ? metadata.filtered_out_evidence_ids.map(String) : []);
        const validCitSet = new Set(Array.isArray(cv.valid_citations) ? cv.valid_citations.map(String) : []);
        const uncitedSet = new Set(Array.isArray(cv.uncited_evidence_ids) ? cv.uncited_evidence_ids.map(String) : []);
        const hasStageMetadata = Array.isArray(metadata.used_evidence_ids) || Array.isArray(metadata.filtered_out_evidence_ids);

        const items = [];
        const byDedup = new Map();
        const steps = Array.isArray(trace && trace.steps) ? trace.steps : [];

        for (const step of steps) {
          if (!step || !step.tool_result || !Array.isArray(step.tool_result.evidence)) continue;
          const stepIdx = step.step_index;
          for (const ev of step.tool_result.evidence) {
            if (!ev || typeof ev !== "object") continue;
            const dKey = evidenceDedupKey(ev);
            if (byDedup.has(dKey)) {
              const existing = byDedup.get(dKey);
              if (!existing.alsoSeenInSteps.includes(stepIdx) && existing.retrievedStep !== stepIdx) {
                existing.alsoSeenInSteps.push(stepIdx);
              }
              continue;
            }
            const idStr = String(ev.id || "");
            const injSignals = (ev.metadata && Array.isArray(ev.metadata.injection_signals))
              ? ev.metadata.injection_signals.map(String)
              : [];

            let relevanceStatus = "uncited";
            if (hasStageMetadata) {
              if (usedSet.has(idStr)) {
                relevanceStatus = "cited";
              } else if (prePrunedSet.has(idStr)) {
                relevanceStatus = "pre_filtered";
              } else if (filteredOutSet.has(idStr) || uncitedSet.has(idStr)) {
                relevanceStatus = "uncited";
              } else if (validCitSet.has(idStr)) {
                relevanceStatus = "cited";
              }
            } else {
              if (validCitSet.has(idStr)) {
                relevanceStatus = "cited";
              } else {
                relevanceStatus = "uncited";
              }
            }

            const entry = {
              item: ev,
              id: idStr,
              retrievedStep: stepIdx,
              alsoSeenInSteps: [],
              relevanceStatus: relevanceStatus,
              injectionSignals: injSignals
            };
            byDedup.set(dKey, entry);
            items.push(entry);
          }
        }
        return items;
      }

      function buildEvidenceCard(entry, compact) {
        const ev = entry.item;
        const card = el("div", "evidence-card" + (entry.injectionSignals.length > 0 ? " has-injection" : ""));

        const top = el("div", "evidence-top");
        const titleRow = el("div", "evidence-title-row");
        if (entry.id) {
          titleRow.appendChild(el("span", "cite-pill", "[" + entry.id + "]"));
        }
        titleRow.appendChild(el("span", "badge badge-slate", String(ev.source_type || "source")));
        titleRow.appendChild(el("span", "", String(ev.title || "(untitled)")));
        top.appendChild(titleRow);

        const chips = el("div", "run-item-badges");
        if (entry.relevanceStatus === "cited") {
          chips.appendChild(el("span", "badge badge-ok", "Cited"));
        } else if (entry.relevanceStatus === "pre_filtered") {
          chips.appendChild(el("span", "badge badge-warn", "Pre-Synthesis Filtered"));
        } else {
          chips.appendChild(el("span", "badge badge-slate", "Uncited/Pruned"));
        }
        if (entry.injectionSignals.length > 0) {
          chips.appendChild(el("span", "badge badge-err", "Injection Signal: " + entry.injectionSignals.join(", ")));
        }
        top.appendChild(chips);
        card.appendChild(top);

        const metaRow = el("div", "evidence-meta");
        metaRow.appendChild(makeSafeLink(ev.url, ev.url || "(no URL)"));
        if (ev.identifier) {
          metaRow.appendChild(el("span", "mono", "ID: " + ev.identifier));
        }
        if (ev.published_date) {
          metaRow.appendChild(el("span", "", "Date: " + ev.published_date));
        }
        metaRow.appendChild(el("span", "", "Step " + entry.retrievedStep + (entry.alsoSeenInSteps.length ? " (also Step " + entry.alsoSeenInSteps.join(", ") + ")" : "")));
        card.appendChild(metaRow);

        const snippetText = String(ev.snippet || "");
        if (snippetText) {
          const preview = compact && snippetText.length > 360
            ? snippetText.slice(0, 357) + "..."
            : snippetText;
          card.appendChild(el("div", "evidence-snippet", preview));
        }
        return card;
      }

      function renderTraceDetail() {
        const trace = state.selectedTrace;
        els.mainPane.replaceChildren();
        if (!trace) {
          els.mainPane.appendChild(el("div", "card empty-state", "Select a trace from the sidebar."));
          return;
        }

        const metadata = (trace.metadata && typeof trace.metadata === "object") ? trace.metadata : {};
        const uiMeta = (trace._ui_meta && typeof trace._ui_meta === "object") ? trace._ui_meta : {};
        const cv = (trace.citation_verification && typeof trace.citation_verification === "object") ? trace.citation_verification : {};
        const steps = Array.isArray(trace.steps) ? trace.steps : [];
        const masterEvidence = collectMasterEvidence(trace);
        const evidenceByDedup = new Map();
        for (const entry of masterEvidence) {
          evidenceByDedup.set(evidenceDedupKey(entry.item), entry);
        }

        // Security warnings banner
        const secWarnings = Array.isArray(metadata.security_warnings) ? metadata.security_warnings : [];
        if (secWarnings.length > 0 || metadata.blocked_by_security_guard) {
          const secBanner = el("div", "banner banner-danger");
          secBanner.appendChild(
            el(
              "div",
              "banner-title",
              metadata.blocked_by_security_guard
                ? "Security Guard Triggered: Request Blocked (" + secWarnings.length + " warning(s))"
                : "Security Warnings Detected (" + secWarnings.length + ")"
            )
          );
          if (secWarnings.length > 0) {
            const ul = el("ul", "banner-list");
            for (const w of secWarnings) {
              const li = document.createElement("li");
              const src = (w && w.source) ? String(w.source) : "unknown";
              const sigs = (w && Array.isArray(w.signals)) ? w.signals.join(", ") : String((w && w.signals) || "");
              li.textContent = src + ": " + sigs;
              ul.appendChild(li);
            }
            secBanner.appendChild(ul);
          }
          els.mainPane.appendChild(secBanner);
        }

        // Failed error banner
        if (trace.status === "failed" && metadata.error) {
          const errBanner = el("div", "banner banner-danger");
          errBanner.appendChild(el("div", "banner-title", "Run Failed" + (metadata.error_type ? " (" + metadata.error_type + ")" : "")));
          errBanner.appendChild(el("div", "mono", String(metadata.error)));
          els.mainPane.appendChild(errBanner);
        }

        // Overview Header Card
        const overviewCard = el("section", "card");
        const ovTop = el("div", "overview-meta-row");
        ovTop.appendChild(el("span", "run-id-pill", trace.run_id));
        ovTop.appendChild(el("span", statusBadgeClass(trace.status), trace.status || "unknown"));
        ovTop.appendChild(el("span", "badge badge-info", trace.mode || "unknown"));
        ovTop.appendChild(el("span", "badge badge-slate", uiMeta.source_origin || "db"));
        if (metadata.out_of_scope) {
          ovTop.appendChild(el("span", "badge badge-warn", "out_of_scope"));
        }
        ovTop.appendChild(el("span", "", formatTimestamp(trace.created_at)));
        overviewCard.appendChild(ovTop);

        overviewCard.appendChild(el("h1", "overview-query", trace.query || "(empty query)"));

        const jumpNav = el("div", "jump-nav");
        const navItems = [
          { href: "#section-timeline", label: "Timeline (" + steps.length + " steps)" },
          { href: "#section-evidence", label: "Evidence (" + masterEvidence.length + " items)" },
          { href: "#section-answer", label: "Final Answer & Citations" }
        ];
        for (const nav of navItems) {
          const link = document.createElement("a");
          link.href = nav.href;
          link.className = "btn";
          link.textContent = nav.label;
          jumpNav.appendChild(link);
        }
        overviewCard.appendChild(jumpNav);

        const metricsGrid = el("div", "metrics-grid");

        // 1. Provider / Model
        const modelsUsed = Array.isArray(metadata.models_used) && metadata.models_used.length > 0
          ? metadata.models_used.join(", ")
          : (trace.model || "n/a");
        const mProv = el("div", "metric-box");
        mProv.appendChild(el("div", "metric-label", "Provider / Model"));
        mProv.appendChild(el("div", "metric-value", (trace.provider || "n/a") + " / " + (trace.model || "n/a")));
        mProv.appendChild(el("div", "metric-sub", "Models used: " + modelsUsed));
        metricsGrid.appendChild(mProv);

        // 2. Latency
        const mLat = el("div", "metric-box");
        mLat.appendChild(el("div", "metric-label", "Total Latency"));
        mLat.appendChild(el("div", "metric-value", formatLatency(trace.total_latency_ms)));
        mLat.appendChild(el("div", "metric-sub", steps.length + " step(s) recorded"));
        metricsGrid.appendChild(mLat);

        // 3. Tokens
        const inTok = Number(metadata.total_input_tokens) || 0;
        const outTok = Number(metadata.total_output_tokens) || 0;
        const mTok = el("div", "metric-box");
        mTok.appendChild(el("div", "metric-label", "Token Usage"));
        mTok.appendChild(el("div", "metric-value", (inTok + outTok).toLocaleString() + " total"));
        mTok.appendChild(el("div", "metric-sub", "In: " + inTok.toLocaleString() + " | Out: " + outTok.toLocaleString()));
        metricsGrid.appendChild(mTok);

        // 4. Confidence Gate
        const mConf = el("div", "metric-box");
        mConf.appendChild(el("div", "metric-label", "Confidence Gate"));
        const hasConf = metadata.final_confidence !== undefined && metadata.final_confidence !== null;
        mConf.appendChild(
          el("div", "metric-value", hasConf ? Number(metadata.final_confidence).toFixed(2) : "n/a")
        );
        const threshText = metadata.confidence_threshold !== undefined && metadata.confidence_threshold !== null
          ? "Threshold: " + Number(metadata.confidence_threshold).toFixed(2)
          : "Threshold: n/a";
        const trigText = metadata.confidence_gate_triggers !== undefined
          ? " | Triggers: " + metadata.confidence_gate_triggers
          : "";
        mConf.appendChild(el("div", "metric-sub", threshText + trigText));
        metricsGrid.appendChild(mConf);

        // 5. Citation Grounding
        const gRatio = cv.grounded_ratio !== undefined ? Number(cv.grounded_ratio) : 1.0;
        const totalCit = cv.total_citations !== undefined ? Number(cv.total_citations) : 0;
        const validCitCount = Array.isArray(cv.valid_citations) ? cv.valid_citations.length : 0;
        const invalidCitCount = Array.isArray(cv.invalid_citations) ? cv.invalid_citations.length : 0;
        const mCit = el("div", "metric-box");
        mCit.appendChild(el("div", "metric-label", "Citation Grounding"));
        mCit.appendChild(el("div", "metric-value", Math.round(gRatio * 100) + "% (" + gRatio.toFixed(2) + ")"));
        mCit.appendChild(
          el(
            "div",
            "metric-sub",
            "Inline refs: " + totalCit + " | Valid IDs: " + validCitCount + (invalidCitCount ? " | Invalid: " + invalidCitCount : "")
          )
        );
        metricsGrid.appendChild(mCit);

        // 6. Fallbacks & Retries
        const fallbacksUsed = Array.isArray(metadata.fallbacks_used) && metadata.fallbacks_used.length > 0
          ? metadata.fallbacks_used
          : _collectFallbacksFromSteps(steps);
        const retriesTotal = metadata.retries_total !== undefined
          ? Number(metadata.retries_total)
          : _collectRetriesFromSteps(steps);
        const mRel = el("div", "metric-box");
        mRel.appendChild(el("div", "metric-label", "Reliability"));
        mRel.appendChild(
          el("div", "metric-value", fallbacksUsed.length + " fallback(s) / " + retriesTotal + " retry(s)")
        );
        mRel.appendChild(
          el("div", "metric-sub", fallbacksUsed.length ? fallbacksUsed.join(", ") : "All primary calls healthy")
        );
        metricsGrid.appendChild(mRel);

        overviewCard.appendChild(metricsGrid);
        els.mainPane.appendChild(overviewCard);

        // Interactive Step-by-Step ReAct Timeline
        const timelineCard = el("section", "card");
        timelineCard.id = "section-timeline";
        const tlHeader = el("div", "section-header");
        tlHeader.appendChild(el("h2", "section-title", "Step-by-Step ReAct Timeline (" + steps.length + " steps)"));
        timelineCard.appendChild(tlHeader);

        if (steps.length === 0) {
          timelineCard.appendChild(el("div", "empty-state", "No execution steps recorded."));
        } else {
          const timeline = el("div", "timeline");
          for (const step of steps) {
            const decision = String(step.decision || "unknown");
            const sCard = el("div", "step-card decision-" + decision.replace(/[^a-zA-Z0-9_-]/g, "_"));

            const sHeader = el("div", "step-header");
            const sLeft = el("div", "step-header-left");
            sLeft.appendChild(el("span", "step-index-label", "Step " + step.step_index));
            sLeft.appendChild(el("span", decisionBadgeClass(decision), decision));

            const tc = step.tool_call;
            const tr = step.tool_result;
            if (tr && tr.fallback_used) {
              sLeft.appendChild(
                el(
                  "span",
                  "badge badge-warn",
                  "Fallback: " + (tr.fallback_from || "?") + " -> " + (tr.tool_name || "?")
                )
              );
            }
            if (tr && Number(tr.retries) > 0) {
              sLeft.appendChild(el("span", "badge badge-warn", "Retries: " + tr.retries));
            }
            if (tr) {
              sLeft.appendChild(
                el(
                  "span",
                  tr.success ? "badge badge-ok" : "badge badge-err",
                  tr.success ? "Tool OK" : "Failed (" + (tr.error_type || "error") + ")"
                )
              );
            }
            sHeader.appendChild(sLeft);

            const latPills = el("div", "run-item-badges");
            latPills.appendChild(el("span", "badge badge-slate", "Step: " + formatShortLatency(step.latency_ms)));
            if (tr && tr.latency_ms !== undefined) {
              latPills.appendChild(el("span", "badge badge-slate", "Tool: " + formatShortLatency(tr.latency_ms)));
            }
            sHeader.appendChild(latPills);
            sCard.appendChild(sHeader);

            if (step.reasoning) {
              sCard.appendChild(el("div", "reasoning-box", step.reasoning));
            }

            if (tc || tr) {
              const tBox = el("div", "tool-box");
              const reqName = (tc && tc.tool_name) ? String(tc.tool_name) : (tr && tr.tool_name ? String(tr.tool_name) : "unknown");
              const execName = (tr && tr.tool_name) ? String(tr.tool_name) : reqName;

              const flowRow = el("div", "tool-flow-row");
              flowRow.appendChild(el("strong", "", "Tool:"));
              if (tr && tr.fallback_used && reqName !== execName) {
                flowRow.appendChild(el("span", "badge badge-slate", reqName));
                flowRow.appendChild(el("span", "", "->"));
                flowRow.appendChild(el("span", "badge badge-warn", execName));
              } else {
                flowRow.appendChild(el("span", "badge badge-info", reqName));
              }
              if (tr && tr.canonical_key) {
                flowRow.appendChild(el("span", "mono", "key=" + tr.canonical_key));
              }
              tBox.appendChild(flowRow);

              if (tc && tc.arguments && Object.keys(tc.arguments).length > 0) {
                const argsPre = el("pre", "args-pre", JSON.stringify(tc.arguments, null, 2));
                tBox.appendChild(argsPre);
              }

              if (tr && tr.summary) {
                tBox.appendChild(el("div", "", tr.summary));
              }
              if (tr && !tr.success && tr.error) {
                tBox.appendChild(el("div", "banner banner-danger", "Error (" + (tr.error_type || "error") + "): " + tr.error));
              }
              if (tr && tr.raw_payload && typeof tr.raw_payload === "object" && tr.raw_payload.primary_error) {
                tBox.appendChild(
                  el(
                    "div",
                    "banner banner-warn",
                    "Primary error (" + (tr.raw_payload.primary_error_type || "error") + "): " + tr.raw_payload.primary_error
                  )
                );
              }

              if (tr && Array.isArray(tr.evidence) && tr.evidence.length > 0) {
                const evWrap = el("div", "step-evidence-list");
                evWrap.appendChild(el("div", "metric-label", "Retrieved Evidence (" + tr.evidence.length + ")"));
                for (const ev of tr.evidence) {
                  const matched = evidenceByDedup.get(evidenceDedupKey(ev));
                  if (matched) {
                    evWrap.appendChild(buildEvidenceCard(matched, true));
                  } else {
                    evWrap.appendChild(
                      buildEvidenceCard(
                        {
                          item: ev,
                          id: String(ev.id || ""),
                          retrievedStep: step.step_index,
                          alsoSeenInSteps: [],
                          relevanceStatus: "uncited",
                          injectionSignals: (ev.metadata && Array.isArray(ev.metadata.injection_signals))
                            ? ev.metadata.injection_signals.map(String)
                            : []
                        },
                        true
                      )
                    );
                  }
                }
                tBox.appendChild(evWrap);
              }

              sCard.appendChild(tBox);
            }

            const rawDetails = document.createElement("details");
            rawDetails.appendChild(el("summary", "", "Raw step & tool payload JSON"));
            rawDetails.appendChild(el("pre", "raw-json-pre", JSON.stringify(step, null, 2)));
            sCard.appendChild(rawDetails);

            timeline.appendChild(sCard);
          }
          timelineCard.appendChild(timeline);
        }
        els.mainPane.appendChild(timelineCard);

        // Evidence & Relevance Filter Panel
        const evCard = el("section", "card");
        evCard.id = "section-evidence";
        const evHeader = el("div", "section-header");
        evHeader.appendChild(el("h2", "section-title", "Evidence & Relevance Filter (" + masterEvidence.length + " unique items)"));
        evCard.appendChild(evHeader);

        const counts = {
          all: masterEvidence.length,
          cited: masterEvidence.filter((e) => e.relevanceStatus === "cited").length,
          pre_filtered: masterEvidence.filter((e) => e.relevanceStatus === "pre_filtered").length,
          uncited: masterEvidence.filter((e) => e.relevanceStatus === "uncited").length,
          injection: masterEvidence.filter((e) => e.injectionSignals.length > 0).length
        };

        const filterBar = el("div", "evidence-filter-bar");
        const filterDefs = [
          { key: "all", label: "All (" + counts.all + ")" },
          { key: "cited", label: "Cited (" + counts.cited + ")" },
          { key: "pre_filtered", label: "Pre-Synthesis Filtered (" + counts.pre_filtered + ")" },
          { key: "uncited", label: "Uncited/Pruned (" + counts.uncited + ")" },
          { key: "injection", label: "Injection Signal (" + counts.injection + ")" }
        ];
        for (const f of filterDefs) {
          const b = el("button", "btn" + (state.evidenceFilter === f.key ? " btn-active" : ""), f.label);
          b.type = "button";
          b.addEventListener("click", function () {
            state.evidenceFilter = f.key;
            renderTraceDetail();
          });
          filterBar.appendChild(b);
        }
        evCard.appendChild(filterBar);

        const visibleEvidence = masterEvidence.filter((entry) => {
          if (state.evidenceFilter === "all") return true;
          if (state.evidenceFilter === "injection") return entry.injectionSignals.length > 0;
          return entry.relevanceStatus === state.evidenceFilter;
        });

        if (visibleEvidence.length === 0) {
          evCard.appendChild(el("div", "empty-state", "No evidence items match this filter."));
        } else {
          const list = el("div", "step-evidence-list");
          for (const entry of visibleEvidence) {
            list.appendChild(buildEvidenceCard(entry, false));
          }
          evCard.appendChild(list);
        }
        els.mainPane.appendChild(evCard);

        // Final Answer + Citation Verification + Raw JSON Toggle
        const ansCard = el("section", "card");
        ansCard.id = "section-answer";
        const ansHeader = el("div", "section-header");
        ansHeader.appendChild(el("h2", "section-title", "Final Answer & Citation Verification"));

        const viewControls = el("div", "run-item-badges");
        const fmtBtn = el("button", "btn" + (state.answerViewMode === "formatted" ? " btn-active" : ""), "Formatted");
        fmtBtn.type = "button";
        fmtBtn.addEventListener("click", function () {
          state.answerViewMode = "formatted";
          renderTraceDetail();
        });
        const rawAnsBtn = el("button", "btn" + (state.answerViewMode === "raw_markdown" ? " btn-active" : ""), "Raw Text");
        rawAnsBtn.type = "button";
        rawAnsBtn.addEventListener("click", function () {
          state.answerViewMode = "raw_markdown";
          renderTraceDetail();
        });
        const rawJsonBtn = el("button", "btn" + (state.showRawTraceJson ? " btn-active" : ""), state.showRawTraceJson ? "Hide Raw Trace JSON" : "Show Raw Trace JSON");
        rawJsonBtn.type = "button";
        rawJsonBtn.addEventListener("click", function () {
          state.showRawTraceJson = !state.showRawTraceJson;
          renderTraceDetail();
        });

        viewControls.appendChild(fmtBtn);
        viewControls.appendChild(rawAnsBtn);
        viewControls.appendChild(rawJsonBtn);
        ansHeader.appendChild(viewControls);
        ansCard.appendChild(ansHeader);

        if (state.answerViewMode === "formatted") {
          renderAnswerSections(ansCard, trace.final_answer);
        } else {
          ansCard.appendChild(el("pre", "raw-json-pre", trace.final_answer || "(empty final_answer)"));
        }

        // Citation verification summary
        const citBox = el("div", "citation-box");
        const citTop = el("div", "run-item-badges");
        citTop.appendChild(el("strong", "", "Citation Verification:"));
        citTop.appendChild(el("span", groundedBadgeClass(gRatio), "Grounded Ratio: " + gRatio.toFixed(4)));
        citTop.appendChild(el("span", "badge badge-slate", "Total Citations: " + totalCit));
        citTop.appendChild(
          el(
            "span",
            "badge badge-ok",
            "Valid IDs: [" + (Array.isArray(cv.valid_citations) ? cv.valid_citations.join(", ") : "") + "]"
          )
        );
        if (Array.isArray(cv.invalid_citations) && cv.invalid_citations.length > 0) {
          citTop.appendChild(el("span", "badge badge-err", "Invalid IDs: [" + cv.invalid_citations.join(", ") + "]"));
        }
        if (Array.isArray(cv.uncited_evidence_ids) && cv.uncited_evidence_ids.length > 0) {
          citTop.appendChild(el("span", "badge badge-slate", "Uncited IDs: [" + cv.uncited_evidence_ids.join(", ") + "]"));
        }
        citBox.appendChild(citTop);
        if (Array.isArray(cv.warnings) && cv.warnings.length > 0) {
          const warnUl = el("ul", "banner-list");
          for (const w of cv.warnings) {
            warnUl.appendChild(el("li", "", String(w)));
          }
          citBox.appendChild(warnUl);
        }
        ansCard.appendChild(citBox);

        if (state.showRawTraceJson) {
          const rawWrap = el("div", "");
          rawWrap.style.marginTop = "12px";
          rawWrap.appendChild(el("pre", "raw-json-pre", JSON.stringify(trace, null, 2)));
          ansCard.appendChild(rawWrap);
        }

        els.mainPane.appendChild(ansCard);
      }

      function _collectFallbacksFromSteps(steps) {
        const list = [];
        for (const st of steps) {
          if (st && st.tool_result && st.tool_result.fallback_used) {
            list.push((st.tool_result.fallback_from || "?") + "->" + (st.tool_result.tool_name || "?"));
          }
        }
        return list;
      }

      function _collectRetriesFromSteps(steps) {
        let sum = 0;
        for (const st of steps) {
          if (st && st.tool_result && Number.isFinite(Number(st.tool_result.retries))) {
            sum += Number(st.tool_result.retries);
          }
        }
        return sum;
      }

      async function selectTrace(runId) {
        state.selectedRunId = runId;
        state.evidenceFilter = "all";
        renderSidebar();

        els.mainPane.replaceChildren(el("div", "card empty-state", "Loading trace " + runId + "..."));
        try {
          const resp = await fetch("/api/traces/" + encodeURIComponent(runId));
          if (!resp.ok) {
            throw new Error("HTTP " + resp.status);
          }
          const data = await resp.json();
          if (state.selectedRunId !== runId) return;
          state.selectedTrace = data;
          renderTraceDetail();
        } catch (err) {
          els.mainPane.replaceChildren(
            el("div", "banner banner-danger", "Failed to load trace '" + runId + "': " + String(err))
          );
        }
      }

      async function loadTraces(preserveSelection) {
        try {
          const [healthResp, tracesResp] = await Promise.all([
            fetch("/api/health"),
            fetch("/api/traces")
          ]);
          if (healthResp.ok) {
            const h = await healthResp.json();
            els.healthSummary.textContent =
              h.trace_count + " trace(s) (DB: " + h.db_trace_count + ", Sample: " + h.sample_trace_count + ")";
          }
          if (!tracesResp.ok) {
            throw new Error("HTTP " + tracesResp.status);
          }
          const traces = await tracesResp.json();
          state.allTraces = Array.isArray(traces) ? traces : [];
          renderSidebar();

          if (state.allTraces.length > 0) {
            const hasSelected = preserveSelection && state.allTraces.some((t) => t.run_id === state.selectedRunId);
            const targetId = hasSelected ? state.selectedRunId : state.allTraces[0].run_id;
            await selectTrace(targetId);
          } else {
            state.selectedRunId = null;
            state.selectedTrace = null;
            els.mainPane.replaceChildren(el("div", "card empty-state", "No traces found in database or sample directory."));
          }
        } catch (err) {
          els.healthSummary.textContent = "Error loading traces";
          els.mainPane.replaceChildren(
            el("div", "banner banner-danger", "Failed to fetch traces: " + String(err))
          );
        }
      }

      els.searchInput.addEventListener("input", renderSidebar);
      els.statusFilter.addEventListener("change", renderSidebar);
      els.modeFilter.addEventListener("change", renderSidebar);
      els.warningsOnly.addEventListener("change", renderSidebar);
      els.fallbacksOnly.addEventListener("change", renderSidebar);
      els.refreshBtn.addEventListener("click", function () {
        loadTraces(true);
      });

      loadTraces(false);
    })();
  </script>
</body>
</html>
"""


class _TraceUIHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        repository: TraceRepository,
    ) -> None:
        self.repository = repository
        super().__init__(server_address, handler_cls)


class _TraceUIRequestHandler(BaseHTTPRequestHandler):
    server: _TraceUIHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_bytes(
        self,
        status: HTTPStatus,
        content_type: str,
        body: bytes,
        *,
        no_store: bool = False,
    ) -> None:
        self.send_response(int(status))
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if no_store:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: HTTPStatus, payload: Any) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(
            status,
            "application/json; charset=utf-8",
            encoded,
            no_store=True,
        )

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path

        if path in {"/", "/index.html"}:
            self._send_bytes(
                HTTPStatus.OK,
                "text/html; charset=utf-8",
                _HTML_PAGE.encode("utf-8"),
            )
            return

        if path == "/api/health":
            self._send_json(HTTPStatus.OK, self.server.repository.health())
            return

        if path == "/api/traces":
            self._send_json(HTTPStatus.OK, self.server.repository.list_traces())
            return

        if path.startswith("/api/traces/"):
            raw_id = path[len("/api/traces/") :]
            run_id = unquote(raw_id)
            trace = self.server.repository.get_trace(run_id)
            if trace is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Trace not found"})
                return
            self._send_json(HTTPStatus.OK, trace)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})


def create_trace_ui_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    traces_dir: str | Path | None = "traces",
    sample_dir: str | Path | None = "outputs/sample_traces",
) -> ThreadingHTTPServer:
    """Create a configured ThreadingHTTPServer serving the Trace Visualizer UI."""
    repo = TraceRepository(traces_dir=traces_dir, sample_dir=sample_dir)
    return _TraceUIHTTPServer((host, int(port)), _TraceUIRequestHandler, repo)

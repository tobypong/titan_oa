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
import sys
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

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


def _extract_tools_from_steps(steps: list[Any]) -> list[str]:
    tools: set[str] = set()
    for step in steps:
        if not isinstance(step, dict):
            continue
        tr = step.get("tool_result")
        tc = step.get("tool_call")
        tool_name = ""
        if isinstance(tr, dict) and str(tr.get("tool_name") or "").strip():
            tool_name = str(tr.get("tool_name")).strip()
        elif isinstance(tc, dict) and str(tc.get("tool_name") or "").strip():
            tool_name = str(tc.get("tool_name")).strip()
        if tool_name:
            tools.add(tool_name)
    return sorted(tools)


def _extract_metadata_fields(
    metadata: dict[str, Any],
    *,
    model: str,
    fallback_default: list[str],
    retries_default: int,
    tools_used: list[str],
) -> dict[str, Any]:
    security_warnings = metadata.get("security_warnings")
    warning_count = len(security_warnings) if isinstance(security_warnings, list) else 0

    raw_fallbacks = metadata.get("fallbacks_used")
    if isinstance(raw_fallbacks, list) and raw_fallbacks:
        fallbacks_used = [str(item) for item in raw_fallbacks]
    else:
        fallbacks_used = list(fallback_default)

    retries_total = (
        _safe_int(metadata.get("retries_total"), 0)
        if "retries_total" in metadata
        else retries_default
    )
    total_input_tokens = _safe_int(metadata.get("total_input_tokens"), 0)
    total_output_tokens = _safe_int(metadata.get("total_output_tokens"), 0)

    raw_models_used = metadata.get("models_used")
    models_used: list[str] = []
    if isinstance(raw_models_used, list):
        for entry in raw_models_used:
            cleaned = str(entry or "").strip()
            if cleaned and cleaned not in models_used:
                models_used.append(cleaned)
    if not models_used and model.strip():
        models_used.append(model.strip())

    evidence_count = _safe_int(metadata.get("evidence_count"), 0)
    retrieved_evidence_count = _safe_int(
        metadata.get("retrieved_evidence_count"),
        evidence_count,
    )

    grounding_audit = metadata.get("grounding_audit")
    if isinstance(grounding_audit, dict) and "passed" in grounding_audit:
        grounding_audit_status = "passed" if bool(grounding_audit["passed"]) else "failed"
    else:
        grounding_audit_status = "none"

    return {
        "final_confidence": _safe_optional_float(metadata.get("final_confidence")),
        "confidence_threshold": _safe_optional_float(metadata.get("confidence_threshold")),
        "confidence_gate_triggers": _safe_int(metadata.get("confidence_gate_triggers"), 0),
        "security_warning_count": warning_count,
        "fallbacks_used": fallbacks_used,
        "retries_total": retries_total,
        "blocked_by_security_guard": bool(metadata.get("blocked_by_security_guard", False)),
        "total_input_tokens": total_input_tokens,
        "total_output_tokens": total_output_tokens,
        "total_tokens": total_input_tokens + total_output_tokens,
        "models_used": models_used,
        "tools_used": sorted({str(t).strip() for t in tools_used if str(t).strip()}),
        "evidence_count": evidence_count,
        "retrieved_evidence_count": retrieved_evidence_count,
        "grounding_audit_status": grounding_audit_status,
        "grounding_revised": bool(metadata.get("grounding_revised", False)),
    }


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
    model = str(trace.get("model") or "")
    status = str(trace.get("status") or "unknown")
    out_of_scope = bool(metadata.get("out_of_scope") or status == "refused")
    meta_fields = _extract_metadata_fields(
        metadata,
        model=model,
        fallback_default=_extract_fallbacks_from_steps(steps),
        retries_default=_extract_retries_from_steps(steps),
        tools_used=_extract_tools_from_steps(steps),
    )

    return {
        "run_id": str(trace.get("run_id") or ""),
        "query": str(trace.get("query") or ""),
        "mode": str(trace.get("mode") or ""),
        "provider": str(trace.get("provider") or ""),
        "model": model,
        "created_at": str(trace.get("created_at") or ""),
        "total_latency_ms": _safe_float(trace.get("total_latency_ms"), 0.0),
        "status": status,
        "out_of_scope": out_of_scope,
        "grounded_ratio": _safe_float(cv.get("grounded_ratio"), 1.0),
        "total_citations": _safe_int(cv.get("total_citations"), 0),
        "step_count": len(steps),
        **meta_fields,
        "source_origin": source_origin,
    }


def _first_param(params: dict[str, list[str]], name: str) -> str:
    values = params.get(name)
    if not values:
        return ""
    return str(values[0] or "").strip()


def _parse_query_float(params: dict[str, list[str]], name: str) -> float | None:
    raw = _first_param(params, name)
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid numeric value for '{name}': {raw!r}") from exc


def _parse_query_int(params: dict[str, list[str]], name: str) -> int | None:
    raw = _first_param(params, name)
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid numeric value for '{name}': {raw!r}") from exc


def _parse_query_bool(params: dict[str, list[str]], name: str) -> bool:
    return _first_param(params, name).lower() in {"1", "true", "yes", "on"}


def _get_token_metric_value(item: dict[str, Any], token_metric: str) -> int:
    if token_metric == "input":
        return _safe_int(item.get("total_input_tokens"), 0)
    if token_metric == "output":
        return _safe_int(item.get("total_output_tokens"), 0)
    if "total_tokens" in item:
        return _safe_int(item.get("total_tokens"), 0)
    return _safe_int(item.get("total_input_tokens"), 0) + _safe_int(
        item.get("total_output_tokens"), 0
    )


def filter_trace_summaries(
    summaries: list[dict[str, Any]],
    query_params: dict[str, list[str]] | None = None,
) -> list[dict[str, Any]]:
    """Filter and sort trace summary dicts according to HTTP query parameters."""
    params = query_params or {}

    q = _first_param(params, "q").lower()
    status_val = _first_param(params, "status")
    mode_val = _first_param(params, "mode")
    provider_val = _first_param(params, "provider")
    model_val = _first_param(params, "model")
    tool_val = _first_param(params, "tool")
    origin_val = _first_param(params, "source_origin")
    audit_val = _first_param(params, "grounding_audit")
    confidence_level = _first_param(params, "confidence_level").lower()
    token_metric = _first_param(params, "token_metric").lower() or "total"
    token_level = _first_param(params, "token_level").lower()
    sort_val = _first_param(params, "sort").lower() or "created_desc"

    min_conf = _parse_query_float(params, "min_confidence")
    max_conf = _parse_query_float(params, "max_confidence")
    min_tokens = _parse_query_int(params, "min_tokens")
    max_tokens = _parse_query_int(params, "max_tokens")
    min_latency_ms = _parse_query_float(params, "min_latency_ms")
    max_latency_ms = _parse_query_float(params, "max_latency_ms")
    min_grounded_ratio = _parse_query_float(params, "min_grounded_ratio")
    max_grounded_ratio = _parse_query_float(params, "max_grounded_ratio")
    min_steps = _parse_query_int(params, "min_steps")
    max_steps = _parse_query_int(params, "max_steps")

    warnings_only = _parse_query_bool(params, "warnings_only")
    fallbacks_only = _parse_query_bool(params, "fallbacks_only")
    retries_only = _parse_query_bool(params, "retries_only")
    confidence_gate_only = _parse_query_bool(params, "confidence_gate_only")
    out_of_scope_only = _parse_query_bool(params, "out_of_scope_only")
    blocked_only = _parse_query_bool(params, "blocked_only")

    filtered: list[dict[str, Any]] = []
    for item in summaries:
        if status_val and status_val != "all" and item.get("status") != status_val:
            continue
        if mode_val and mode_val != "all" and item.get("mode") != mode_val:
            continue
        if provider_val and provider_val != "all" and item.get("provider") != provider_val:
            continue
        if model_val and model_val != "all":
            models_used = item.get("models_used") if isinstance(item.get("models_used"), list) else []
            if item.get("model") != model_val and model_val not in models_used:
                continue
        if tool_val and tool_val != "all":
            tools_used = item.get("tools_used") if isinstance(item.get("tools_used"), list) else []
            if tool_val == "none":
                if len(tools_used) != 0:
                    continue
            elif tool_val not in tools_used:
                continue
        if origin_val and origin_val != "all" and (item.get("source_origin") or "db") != origin_val:
            continue
        if audit_val and audit_val != "all":
            audit_status = str(item.get("grounding_audit_status") or "none")
            if audit_val == "revised":
                if not bool(item.get("grounding_revised", False)):
                    continue
            elif audit_status != audit_val:
                continue

        conf = _safe_optional_float(item.get("final_confidence"))
        if confidence_level and confidence_level != "all":
            if confidence_level == "high" and not (conf is not None and conf >= 0.8):
                continue
            if confidence_level == "medium" and not (conf is not None and 0.5 <= conf < 0.8):
                continue
            if confidence_level == "low" and not (conf is not None and conf < 0.5):
                continue
            if confidence_level == "recorded" and conf is None:
                continue
            if confidence_level == "missing" and conf is not None:
                continue
        if min_conf is not None and (conf is None or conf < min_conf):
            continue
        if max_conf is not None and (conf is None or conf > max_conf):
            continue

        tok = _get_token_metric_value(item, token_metric)
        if token_level and token_level != "all":
            if token_level == "zero" and tok != 0:
                continue
            if token_level == "low" and not (0 < tok < 2000):
                continue
            if token_level == "medium" and not (2000 <= tok <= 10000):
                continue
            if token_level == "high" and not (tok > 10000):
                continue
        if min_tokens is not None and tok < min_tokens:
            continue
        if max_tokens is not None and tok > max_tokens:
            continue

        lat = _safe_float(item.get("total_latency_ms"), 0.0)
        if min_latency_ms is not None and lat < min_latency_ms:
            continue
        if max_latency_ms is not None and lat > max_latency_ms:
            continue

        ratio = _safe_float(item.get("grounded_ratio"), 1.0)
        if min_grounded_ratio is not None and ratio < min_grounded_ratio:
            continue
        if max_grounded_ratio is not None and ratio > max_grounded_ratio:
            continue

        steps = _safe_int(item.get("step_count"), 0)
        if min_steps is not None and steps < min_steps:
            continue
        if max_steps is not None and steps > max_steps:
            continue

        if warnings_only and not (
            _safe_int(item.get("security_warning_count"), 0) > 0
            or bool(item.get("blocked_by_security_guard", False))
        ):
            continue
        if fallbacks_only and not (
            isinstance(item.get("fallbacks_used"), list) and len(item["fallbacks_used"]) > 0
        ):
            continue
        if retries_only and not (_safe_int(item.get("retries_total"), 0) > 0):
            continue
        if confidence_gate_only and not (_safe_int(item.get("confidence_gate_triggers"), 0) > 0):
            continue
        if out_of_scope_only and not bool(item.get("out_of_scope", False)):
            continue
        if blocked_only and not bool(item.get("blocked_by_security_guard", False)):
            continue

        if q:
            models_used = item.get("models_used") if isinstance(item.get("models_used"), list) else []
            tools_used = item.get("tools_used") if isinstance(item.get("tools_used"), list) else []
            hay = " ".join(
                [
                    str(item.get("run_id") or ""),
                    str(item.get("query") or ""),
                    str(item.get("provider") or ""),
                    str(item.get("model") or ""),
                    " ".join(str(m) for m in models_used),
                    " ".join(str(t) for t in tools_used),
                ]
            ).lower()
            if q not in hay:
                continue

        filtered.append(item)

    if sort_val == "created_asc":
        filtered.sort(key=_sort_key_created_at)
    elif sort_val == "confidence_desc":
        filtered.sort(
            key=lambda it: (
                0 if _safe_optional_float(it.get("final_confidence")) is not None else 1,
                -(_safe_optional_float(it.get("final_confidence")) or 0.0),
                -_sort_key_created_at(it)[0],
                str(it.get("run_id") or ""),
            )
        )
    elif sort_val == "confidence_asc":
        filtered.sort(
            key=lambda it: (
                0 if _safe_optional_float(it.get("final_confidence")) is not None else 1,
                _safe_optional_float(it.get("final_confidence")) or 0.0,
                -_sort_key_created_at(it)[0],
                str(it.get("run_id") or ""),
            )
        )
    elif sort_val == "tokens_desc":
        filtered.sort(
            key=lambda it: (
                -_get_token_metric_value(it, token_metric),
                -_sort_key_created_at(it)[0],
            )
        )
    elif sort_val == "tokens_asc":
        filtered.sort(
            key=lambda it: (
                _get_token_metric_value(it, token_metric),
                -_sort_key_created_at(it)[0],
            )
        )
    elif sort_val == "latency_desc":
        filtered.sort(
            key=lambda it: (
                -_safe_float(it.get("total_latency_ms"), 0.0),
                -_sort_key_created_at(it)[0],
            )
        )
    elif sort_val == "latency_asc":
        filtered.sort(
            key=lambda it: (
                _safe_float(it.get("total_latency_ms"), 0.0),
                -_sort_key_created_at(it)[0],
            )
        )
    elif sort_val == "steps_desc":
        filtered.sort(
            key=lambda it: (
                -_safe_int(it.get("step_count"), 0),
                -_sort_key_created_at(it)[0],
            )
        )
    elif sort_val == "steps_asc":
        filtered.sort(
            key=lambda it: (
                _safe_int(it.get("step_count"), 0),
                -_sort_key_created_at(it)[0],
            )
        )
    elif sort_val == "grounded_asc":
        filtered.sort(
            key=lambda it: (
                _safe_float(it.get("grounded_ratio"), 1.0),
                -_sort_key_created_at(it)[0],
            )
        )
    elif sort_val == "grounded_desc":
        filtered.sort(
            key=lambda it: (
                -_safe_float(it.get("grounded_ratio"), 1.0),
                -_sort_key_created_at(it)[0],
            )
        )
    else:
        filtered.sort(key=_sort_key_created_at, reverse=True)

    return filtered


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
        tool_sets: dict[str, set[str]] = {}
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
                t_name = str(row["tool_name"] or "").strip()
                if t_name:
                    tool_sets.setdefault(rid, set()).add(t_name)
                if row["fallback_used"]:
                    fb_from = str(row["fallback_from"] or "unknown")
                    to_tool = t_name or "unknown"
                    fallback_rows.setdefault(rid, []).append(f"{fb_from}->{to_tool}")

        summaries: dict[str, dict[str, Any]] = {}
        for item in store.list_traces(limit=max(1000, run_count + 10)):
            run_id = str(item.get("run_id") or "").strip()
            if not _is_safe_run_id(run_id):
                continue
            metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
            model = str(item.get("model") or "")
            status = str(item.get("status") or "unknown")
            out_of_scope = bool(item.get("out_of_scope") or status == "refused")
            meta_fields = _extract_metadata_fields(
                metadata,
                model=model,
                fallback_default=fallback_rows.get(run_id, []),
                retries_default=retry_totals.get(run_id, 0),
                tools_used=sorted(tool_sets.get(run_id, set())),
            )

            summaries[run_id] = {
                "run_id": run_id,
                "query": str(item.get("query") or ""),
                "mode": str(item.get("mode") or ""),
                "provider": str(item.get("provider") or ""),
                "model": model,
                "created_at": str(item.get("created_at") or ""),
                "total_latency_ms": _safe_float(item.get("total_latency_ms"), 0.0),
                "status": status,
                "out_of_scope": out_of_scope,
                "grounded_ratio": _safe_float(item.get("grounded_ratio"), 1.0),
                "total_citations": _safe_int(item.get("total_citations"), 0),
                "step_count": step_counts.get(run_id, 0),
                **meta_fields,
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

    def list_traces(
        self,
        query_params: dict[str, list[str]] | None = None,
    ) -> list[dict[str, Any]]:
        ordered, _, _, _, _ = self._collect_index()
        if query_params:
            return filter_trace_summaries(ordered, query_params)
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
      grid-template-columns: 400px 1fr;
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
      flex-shrink: 0;
    }

    .search-input, .select-input, .meta-input, .meta-select {
      width: 100%;
      padding: 7px 10px;
      border: 1px solid var(--border-strong);
      border-radius: 7px;
      background: var(--surface);
      color: var(--text);
      font-size: 13px;
      font-family: var(--font-sans);
    }
    .meta-input, .meta-select {
      padding: 4px 7px;
      font-size: 12px;
      border-radius: 6px;
    }
    .search-input:focus, .select-input:focus, .meta-input:focus, .meta-select:focus {
      outline: 2px solid var(--accent-soft);
      border-color: var(--accent);
    }

    .filter-row {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 8px;
    }

    .filter-toolbar {
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .filter-toolbar .meta-select {
      flex: 1;
      min-width: 0;
    }
    .btn-compact {
      padding: 4px 8px;
      font-size: 11.5px;
      white-space: nowrap;
      display: inline-flex;
      align-items: center;
      gap: 5px;
    }
    .btn:disabled {
      opacity: 0.45;
      cursor: not-allowed;
    }

    .count-pill {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      min-width: 16px;
      height: 16px;
      padding: 0 5px;
      border-radius: 999px;
      font-size: 10.5px;
      font-weight: 700;
      background: var(--accent);
      color: #ffffff;
    }
    .btn-active .count-pill {
      background: #ffffff;
      color: var(--accent);
    }

    .metadata-filters-panel {
      display: flex;
      flex-direction: column;
      gap: 8px;
      padding: 8px;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 8px;
      max-height: 44vh;
      overflow-y: auto;
    }
    .metadata-filters-panel[hidden] {
      display: none;
    }

    .meta-group {
      display: flex;
      flex-direction: column;
      gap: 5px;
      padding-bottom: 7px;
      border-bottom: 1px solid var(--border);
    }
    .meta-group:last-child {
      padding-bottom: 0;
      border-bottom: none;
    }
    .meta-group-header {
      font-size: 10.5px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      color: var(--text-faint);
    }

    .meta-select-row {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 6px;
    }

    .meta-range-row {
      display: grid;
      grid-template-columns: 88px 1fr 1fr;
      gap: 6px;
      align-items: center;
    }
    .meta-range-label {
      font-size: 11.5px;
      color: var(--text-muted);
      font-weight: 500;
      white-space: nowrap;
    }

    .filter-flags-grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 4px 8px;
      font-size: 11.5px;
      color: var(--text-muted);
    }

    .filter-toggles {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      font-size: 12px;
      color: var(--text-muted);
    }

    .active-chips {
      display: flex;
      flex-wrap: wrap;
      gap: 4px;
    }
    .filter-chip {
      appearance: none;
      border: 1px solid #93c5fd;
      background: var(--accent-soft);
      color: var(--accent-text);
      border-radius: 999px;
      padding: 1px 7px;
      font-size: 11px;
      font-weight: 600;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 4px;
      line-height: 1.4;
    }
    .filter-chip:hover {
      background: #bfdbfe;
    }

    .run-item-meta {
      font-size: 11px;
      color: var(--text-faint);
      font-family: var(--font-mono);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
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
        grid-template-rows: minmax(320px, 48vh) 1fr;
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
            placeholder="Search query, run_id, model, tool..."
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
          <div class="filter-toolbar">
            <select id="sort-select" class="meta-select" aria-label="Sort traces">
              <option value="created_desc">Sort: Newest</option>
              <option value="created_asc">Sort: Oldest</option>
              <option value="confidence_desc">Confidence: High → Low</option>
              <option value="confidence_asc">Confidence: Low → High</option>
              <option value="tokens_desc">Tokens: High → Low</option>
              <option value="tokens_asc">Tokens: Low → High</option>
              <option value="latency_desc">Latency: High → Low</option>
              <option value="latency_asc">Latency: Low → High</option>
              <option value="steps_desc">Steps: High → Low</option>
              <option value="grounded_asc">Grounded: Low → High</option>
            </select>
            <button
              id="toggle-metadata-filters"
              type="button"
              class="btn btn-compact btn-active"
              aria-expanded="true"
              aria-controls="metadata-filters-panel"
            >
              <span>Metadata</span>
              <span id="active-filter-count" class="count-pill" hidden>0</span>
            </button>
            <button id="reset-filters-btn" type="button" class="btn btn-compact" disabled>Reset</button>
          </div>
          <div id="metadata-filters-panel" class="metadata-filters-panel" aria-label="Metadata filters">
            <div class="meta-group">
              <div class="meta-group-header">Confidence Level</div>
              <select id="confidence-level-filter" class="meta-select" aria-label="Confidence level preset">
                <option value="all">Any confidence</option>
                <option value="high">High (≥ 0.80)</option>
                <option value="medium">Medium (0.50–0.79)</option>
                <option value="low">Low (&lt; 0.50)</option>
                <option value="recorded">Recorded only</option>
                <option value="missing">Missing (n/a)</option>
              </select>
              <div class="meta-range-row">
                <span class="meta-range-label">Range (0–1)</span>
                <input id="confidence-min" class="meta-input" type="number" min="0" max="1" step="0.05" placeholder="Min" aria-label="Minimum confidence">
                <input id="confidence-max" class="meta-input" type="number" min="0" max="1" step="0.05" placeholder="Max" aria-label="Maximum confidence">
              </div>
            </div>

            <div class="meta-group">
              <div class="meta-group-header">Token Usage</div>
              <div class="meta-select-row">
                <select id="token-metric-filter" class="meta-select" aria-label="Token usage metric">
                  <option value="total">Total tokens</option>
                  <option value="input">Input tokens</option>
                  <option value="output">Output tokens</option>
                </select>
                <select id="token-level-filter" class="meta-select" aria-label="Token usage preset">
                  <option value="all">Any usage</option>
                  <option value="zero">0 tok</option>
                  <option value="low">Low (&lt; 2k)</option>
                  <option value="medium">Medium (2k–10k)</option>
                  <option value="high">High (&gt; 10k)</option>
                </select>
              </div>
              <div class="meta-range-row">
                <span class="meta-range-label">Range (tok)</span>
                <input id="tokens-min" class="meta-input" type="number" min="0" step="500" placeholder="Min" aria-label="Minimum tokens">
                <input id="tokens-max" class="meta-input" type="number" min="0" step="500" placeholder="Max" aria-label="Maximum tokens">
              </div>
            </div>

            <div class="meta-group">
              <div class="meta-group-header">Numeric Ranges</div>
              <div class="meta-range-row">
                <span class="meta-range-label">Latency (ms)</span>
                <input id="latency-min" class="meta-input" type="number" min="0" step="500" placeholder="Min" aria-label="Minimum latency in ms">
                <input id="latency-max" class="meta-input" type="number" min="0" step="500" placeholder="Max" aria-label="Maximum latency in ms">
              </div>
              <div class="meta-range-row">
                <span class="meta-range-label">Grounded</span>
                <input id="grounded-min" class="meta-input" type="number" min="0" max="1" step="0.05" placeholder="Min" aria-label="Minimum grounded ratio">
                <input id="grounded-max" class="meta-input" type="number" min="0" max="1" step="0.05" placeholder="Max" aria-label="Maximum grounded ratio">
              </div>
              <div class="meta-range-row">
                <span class="meta-range-label">Steps</span>
                <input id="steps-min" class="meta-input" type="number" min="0" step="1" placeholder="Min" aria-label="Minimum steps">
                <input id="steps-max" class="meta-input" type="number" min="0" step="1" placeholder="Max" aria-label="Maximum steps">
              </div>
            </div>

            <div class="meta-group">
              <div class="meta-group-header">Metadata &amp; Sources</div>
              <div class="meta-select-row">
                <select id="provider-filter" class="meta-select" aria-label="Filter by provider">
                  <option value="all">All providers</option>
                </select>
                <select id="model-filter" class="meta-select" aria-label="Filter by model">
                  <option value="all">All models</option>
                </select>
              </div>
              <div class="meta-select-row">
                <select id="tool-filter" class="meta-select" aria-label="Filter by tool used">
                  <option value="all">All tools</option>
                  <option value="none">No tools (0)</option>
                </select>
                <select id="origin-filter" class="meta-select" aria-label="Filter by source origin">
                  <option value="all">All origins</option>
                  <option value="db">db</option>
                  <option value="sample">sample</option>
                  <option value="db+sample">db+sample</option>
                </select>
              </div>
              <select id="audit-filter" class="meta-select" aria-label="Filter by grounding audit status">
                <option value="all">All grounding audits</option>
                <option value="passed">Audit passed</option>
                <option value="failed">Audit failed</option>
                <option value="none">Not audited</option>
                <option value="revised">Auto-revised</option>
              </select>
            </div>

            <div class="meta-group">
              <div class="meta-group-header">Flags</div>
              <div class="filter-flags-grid">
                <label class="checkbox-label">
                  <input id="warnings-only" type="checkbox">
                  <span>Warnings only</span>
                </label>
                <label class="checkbox-label">
                  <input id="fallbacks-only" type="checkbox">
                  <span>Fallbacks only</span>
                </label>
                <label class="checkbox-label">
                  <input id="retries-only" type="checkbox">
                  <span>Retries only</span>
                </label>
                <label class="checkbox-label">
                  <input id="confidence-gate-only" type="checkbox">
                  <span>Conf. gate triggered</span>
                </label>
                <label class="checkbox-label">
                  <input id="out-of-scope-only" type="checkbox">
                  <span>Out of scope</span>
                </label>
                <label class="checkbox-label">
                  <input id="blocked-only" type="checkbox">
                  <span>Security blocked</span>
                </label>
              </div>
            </div>
          </div>
          <div id="active-filter-chips" class="active-chips" aria-label="Active filters"></div>
          <div class="filter-toggles">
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
        sortSelect: document.getElementById("sort-select"),
        toggleMetaBtn: document.getElementById("toggle-metadata-filters"),
        metaPanel: document.getElementById("metadata-filters-panel"),
        activeFilterCount: document.getElementById("active-filter-count"),
        resetFiltersBtn: document.getElementById("reset-filters-btn"),
        activeFilterChips: document.getElementById("active-filter-chips"),
        confidenceLevelFilter: document.getElementById("confidence-level-filter"),
        confidenceMin: document.getElementById("confidence-min"),
        confidenceMax: document.getElementById("confidence-max"),
        tokenMetricFilter: document.getElementById("token-metric-filter"),
        tokenLevelFilter: document.getElementById("token-level-filter"),
        tokensMin: document.getElementById("tokens-min"),
        tokensMax: document.getElementById("tokens-max"),
        latencyMin: document.getElementById("latency-min"),
        latencyMax: document.getElementById("latency-max"),
        groundedMin: document.getElementById("grounded-min"),
        groundedMax: document.getElementById("grounded-max"),
        stepsMin: document.getElementById("steps-min"),
        stepsMax: document.getElementById("steps-max"),
        providerFilter: document.getElementById("provider-filter"),
        modelFilter: document.getElementById("model-filter"),
        toolFilter: document.getElementById("tool-filter"),
        originFilter: document.getElementById("origin-filter"),
        auditFilter: document.getElementById("audit-filter"),
        warningsOnly: document.getElementById("warnings-only"),
        fallbacksOnly: document.getElementById("fallbacks-only"),
        retriesOnly: document.getElementById("retries-only"),
        confidenceGateOnly: document.getElementById("confidence-gate-only"),
        outOfScopeOnly: document.getElementById("out-of-scope-only"),
        blockedOnly: document.getElementById("blocked-only"),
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

      function confidenceBadgeClass(val) {
        if (val === null || val === undefined || !Number.isFinite(Number(val))) return "badge badge-slate";
        const num = Number(val);
        if (num >= 0.8) return "badge badge-ok";
        if (num >= 0.5) return "badge badge-warn";
        return "badge badge-err";
      }

      function parseOptionalNumber(raw) {
        if (raw === null || raw === undefined) return null;
        const s = String(raw).trim();
        if (!s) return null;
        const num = Number(s);
        return Number.isFinite(num) ? num : null;
      }

      function formatShortTokens(n) {
        const num = Number(n);
        if (!Number.isFinite(num) || num <= 0) return "0 tok";
        if (num >= 1000) return (num / 1000).toFixed(1) + "k tok";
        return Math.round(num) + " tok";
      }

      function getTokenMetricValue(item, metric) {
        const inTok = Number(item && item.total_input_tokens) || 0;
        const outTok = Number(item && item.total_output_tokens) || 0;
        if (metric === "input") return inTok;
        if (metric === "output") return outTok;
        if (item && item.total_tokens !== undefined && item.total_tokens !== null && Number.isFinite(Number(item.total_tokens))) {
          return Number(item.total_tokens);
        }
        return inTok + outTok;
      }

      function getOptionalConfidence(item) {
        if (!item || item.final_confidence === null || item.final_confidence === undefined) return null;
        const num = Number(item.final_confidence);
        return Number.isFinite(num) ? num : null;
      }

      function createdAtMs(item) {
        if (!item || !item.created_at) return 0;
        const t = Date.parse(item.created_at);
        return Number.isFinite(t) ? t : 0;
      }

      function populateDynamicFilterOptions(traces) {
        const providers = new Set();
        const models = new Set();
        const tools = new Set();
        for (const item of traces) {
          if (item && item.provider) providers.add(String(item.provider));
          if (item && item.model) models.add(String(item.model));
          if (item && Array.isArray(item.models_used)) {
            for (const m of item.models_used) {
              if (m) models.add(String(m));
            }
          }
          if (item && Array.isArray(item.tools_used)) {
            for (const t of item.tools_used) {
              if (t) tools.add(String(t));
            }
          }
        }

        function rebuildSelect(selectEl, fixedOptions, dynamicValues) {
          const prev = selectEl.value;
          selectEl.replaceChildren();
          for (const optDef of fixedOptions) {
            const opt = document.createElement("option");
            opt.value = optDef.value;
            opt.textContent = optDef.label;
            selectEl.appendChild(opt);
          }
          const sorted = Array.from(dynamicValues).sort();
          for (const val of sorted) {
            const opt = document.createElement("option");
            opt.value = val;
            opt.textContent = val;
            selectEl.appendChild(opt);
          }
          const validValues = new Set(Array.from(selectEl.options).map((o) => o.value));
          selectEl.value = validValues.has(prev) ? prev : "all";
        }

        rebuildSelect(els.providerFilter, [{ value: "all", label: "All providers" }], providers);
        rebuildSelect(els.modelFilter, [{ value: "all", label: "All models" }], models);
        rebuildSelect(
          els.toolFilter,
          [
            { value: "all", label: "All tools" },
            { value: "none", label: "No tools (0)" }
          ],
          tools
        );
      }

      function getActiveFilterDescriptors() {
        const chips = [];
        const q = els.searchInput.value.trim();
        if (q) {
          chips.push({ label: "Search: " + q, clear: function () { els.searchInput.value = ""; } });
        }
        if (els.statusFilter.value !== "all") {
          chips.push({ label: "Status: " + els.statusFilter.value, clear: function () { els.statusFilter.value = "all"; } });
        }
        if (els.modeFilter.value !== "all") {
          chips.push({ label: "Mode: " + els.modeFilter.value, clear: function () { els.modeFilter.value = "all"; } });
        }
        if (els.confidenceLevelFilter.value !== "all") {
          chips.push({ label: "Conf: " + els.confidenceLevelFilter.value, clear: function () { els.confidenceLevelFilter.value = "all"; } });
        }
        const cMin = parseOptionalNumber(els.confidenceMin.value);
        const cMax = parseOptionalNumber(els.confidenceMax.value);
        if (cMin !== null || cMax !== null) {
          chips.push({
            label: "Conf: " + (cMin !== null ? cMin : "0") + "–" + (cMax !== null ? cMax : "1"),
            clear: function () { els.confidenceMin.value = ""; els.confidenceMax.value = ""; }
          });
        }
        const tokMetric = els.tokenMetricFilter.value;
        const tokMetricLabel = tokMetric === "total" ? "Tok" : (tokMetric === "input" ? "InTok" : "OutTok");
        if (els.tokenLevelFilter.value !== "all") {
          chips.push({ label: tokMetricLabel + ": " + els.tokenLevelFilter.value, clear: function () { els.tokenLevelFilter.value = "all"; } });
        }
        const tMin = parseOptionalNumber(els.tokensMin.value);
        const tMax = parseOptionalNumber(els.tokensMax.value);
        if (tMin !== null || tMax !== null) {
          chips.push({
            label: tokMetricLabel + ": " + (tMin !== null ? tMin : "0") + "–" + (tMax !== null ? tMax : "∞"),
            clear: function () { els.tokensMin.value = ""; els.tokensMax.value = ""; }
          });
        }
        const lMin = parseOptionalNumber(els.latencyMin.value);
        const lMax = parseOptionalNumber(els.latencyMax.value);
        if (lMin !== null || lMax !== null) {
          chips.push({
            label: "Lat: " + (lMin !== null ? lMin : "0") + "–" + (lMax !== null ? lMax : "∞") + "ms",
            clear: function () { els.latencyMin.value = ""; els.latencyMax.value = ""; }
          });
        }
        const gMin = parseOptionalNumber(els.groundedMin.value);
        const gMax = parseOptionalNumber(els.groundedMax.value);
        if (gMin !== null || gMax !== null) {
          chips.push({
            label: "Grounded: " + (gMin !== null ? gMin : "0") + "–" + (gMax !== null ? gMax : "1"),
            clear: function () { els.groundedMin.value = ""; els.groundedMax.value = ""; }
          });
        }
        const sMin = parseOptionalNumber(els.stepsMin.value);
        const sMax = parseOptionalNumber(els.stepsMax.value);
        if (sMin !== null || sMax !== null) {
          chips.push({
            label: "Steps: " + (sMin !== null ? sMin : "0") + "–" + (sMax !== null ? sMax : "∞"),
            clear: function () { els.stepsMin.value = ""; els.stepsMax.value = ""; }
          });
        }
        if (els.providerFilter.value !== "all") {
          chips.push({ label: "Provider: " + els.providerFilter.value, clear: function () { els.providerFilter.value = "all"; } });
        }
        if (els.modelFilter.value !== "all") {
          chips.push({ label: "Model: " + els.modelFilter.value, clear: function () { els.modelFilter.value = "all"; } });
        }
        if (els.toolFilter.value !== "all") {
          chips.push({ label: "Tool: " + els.toolFilter.value, clear: function () { els.toolFilter.value = "all"; } });
        }
        if (els.originFilter.value !== "all") {
          chips.push({ label: "Origin: " + els.originFilter.value, clear: function () { els.originFilter.value = "all"; } });
        }
        if (els.auditFilter.value !== "all") {
          chips.push({ label: "Audit: " + els.auditFilter.value, clear: function () { els.auditFilter.value = "all"; } });
        }
        if (els.warningsOnly.checked) {
          chips.push({ label: "Warnings", clear: function () { els.warningsOnly.checked = false; } });
        }
        if (els.fallbacksOnly.checked) {
          chips.push({ label: "Fallbacks", clear: function () { els.fallbacksOnly.checked = false; } });
        }
        if (els.retriesOnly.checked) {
          chips.push({ label: "Retries", clear: function () { els.retriesOnly.checked = false; } });
        }
        if (els.confidenceGateOnly.checked) {
          chips.push({ label: "Conf. gate", clear: function () { els.confidenceGateOnly.checked = false; } });
        }
        if (els.outOfScopeOnly.checked) {
          chips.push({ label: "Out of scope", clear: function () { els.outOfScopeOnly.checked = false; } });
        }
        if (els.blockedOnly.checked) {
          chips.push({ label: "Blocked", clear: function () { els.blockedOnly.checked = false; } });
        }
        return chips;
      }

      function resetAllFilters() {
        els.searchInput.value = "";
        els.statusFilter.value = "all";
        els.modeFilter.value = "all";
        els.sortSelect.value = "created_desc";
        els.confidenceLevelFilter.value = "all";
        els.confidenceMin.value = "";
        els.confidenceMax.value = "";
        els.tokenMetricFilter.value = "total";
        els.tokenLevelFilter.value = "all";
        els.tokensMin.value = "";
        els.tokensMax.value = "";
        els.latencyMin.value = "";
        els.latencyMax.value = "";
        els.groundedMin.value = "";
        els.groundedMax.value = "";
        els.stepsMin.value = "";
        els.stepsMax.value = "";
        els.providerFilter.value = "all";
        els.modelFilter.value = "all";
        els.toolFilter.value = "all";
        els.originFilter.value = "all";
        els.auditFilter.value = "all";
        els.warningsOnly.checked = false;
        els.fallbacksOnly.checked = false;
        els.retriesOnly.checked = false;
        els.confidenceGateOnly.checked = false;
        els.outOfScopeOnly.checked = false;
        els.blockedOnly.checked = false;
        renderSidebar();
      }

      function compareTraces(a, b, sortVal, tokenMetric) {
        if (sortVal === "created_asc") {
          return createdAtMs(a) - createdAtMs(b);
        }
        if (sortVal === "confidence_desc" || sortVal === "confidence_asc") {
          const ca = getOptionalConfidence(a);
          const cb = getOptionalConfidence(b);
          if (ca === null && cb !== null) return 1;
          if (ca !== null && cb === null) return -1;
          if (ca !== null && cb !== null && ca !== cb) {
            return sortVal === "confidence_desc" ? (cb - ca) : (ca - cb);
          }
          return createdAtMs(b) - createdAtMs(a);
        }
        if (sortVal === "tokens_desc" || sortVal === "tokens_asc") {
          const ta = getTokenMetricValue(a, tokenMetric);
          const tb = getTokenMetricValue(b, tokenMetric);
          if (ta !== tb) return sortVal === "tokens_desc" ? (tb - ta) : (ta - tb);
          return createdAtMs(b) - createdAtMs(a);
        }
        if (sortVal === "latency_desc" || sortVal === "latency_asc") {
          const la = Number(a.total_latency_ms) || 0;
          const lb = Number(b.total_latency_ms) || 0;
          if (la !== lb) return sortVal === "latency_desc" ? (lb - la) : (la - lb);
          return createdAtMs(b) - createdAtMs(a);
        }
        if (sortVal === "steps_desc") {
          const sa = Number(a.step_count) || 0;
          const sb = Number(b.step_count) || 0;
          if (sa !== sb) return sb - sa;
          return createdAtMs(b) - createdAtMs(a);
        }
        if (sortVal === "grounded_asc") {
          const ga = Number(a.grounded_ratio);
          const gb = Number(b.grounded_ratio);
          const va = Number.isFinite(ga) ? ga : 1.0;
          const vb = Number.isFinite(gb) ? gb : 1.0;
          if (va !== vb) return va - vb;
          return createdAtMs(b) - createdAtMs(a);
        }
        return createdAtMs(b) - createdAtMs(a);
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
        const sortVal = els.sortSelect.value;
        const confLevel = els.confidenceLevelFilter.value;
        const confMin = parseOptionalNumber(els.confidenceMin.value);
        const confMax = parseOptionalNumber(els.confidenceMax.value);
        const tokMetric = els.tokenMetricFilter.value;
        const tokLevel = els.tokenLevelFilter.value;
        const tokMin = parseOptionalNumber(els.tokensMin.value);
        const tokMax = parseOptionalNumber(els.tokensMax.value);
        const latMin = parseOptionalNumber(els.latencyMin.value);
        const latMax = parseOptionalNumber(els.latencyMax.value);
        const groundMin = parseOptionalNumber(els.groundedMin.value);
        const groundMax = parseOptionalNumber(els.groundedMax.value);
        const stepsMin = parseOptionalNumber(els.stepsMin.value);
        const stepsMax = parseOptionalNumber(els.stepsMax.value);
        const providerVal = els.providerFilter.value;
        const modelVal = els.modelFilter.value;
        const toolVal = els.toolFilter.value;
        const originVal = els.originFilter.value;
        const auditVal = els.auditFilter.value;
        const warnOnly = els.warningsOnly.checked;
        const fbOnly = els.fallbacksOnly.checked;
        const retriesOnly = els.retriesOnly.checked;
        const gateOnly = els.confidenceGateOnly.checked;
        const oosOnly = els.outOfScopeOnly.checked;
        const blockedOnly = els.blockedOnly.checked;

        const filtered = state.allTraces.filter((item) => {
          if (statusVal !== "all" && item.status !== statusVal) return false;
          if (modeVal !== "all" && item.mode !== modeVal) return false;
          if (providerVal !== "all" && item.provider !== providerVal) return false;
          if (modelVal !== "all") {
            const modelsUsed = Array.isArray(item.models_used) ? item.models_used : [];
            if (item.model !== modelVal && !modelsUsed.includes(modelVal)) return false;
          }
          if (toolVal !== "all") {
            const toolsUsed = Array.isArray(item.tools_used) ? item.tools_used : [];
            if (toolVal === "none") {
              if (toolsUsed.length !== 0) return false;
            } else if (!toolsUsed.includes(toolVal)) {
              return false;
            }
          }
          if (originVal !== "all" && (item.source_origin || "db") !== originVal) return false;
          if (auditVal !== "all") {
            const aStatus = item.grounding_audit_status || "none";
            if (auditVal === "revised") {
              if (!item.grounding_revised) return false;
            } else if (aStatus !== auditVal) {
              return false;
            }
          }

          const conf = getOptionalConfidence(item);
          if (confLevel !== "all") {
            if (confLevel === "high" && !(conf !== null && conf >= 0.8)) return false;
            if (confLevel === "medium" && !(conf !== null && conf >= 0.5 && conf < 0.8)) return false;
            if (confLevel === "low" && !(conf !== null && conf < 0.5)) return false;
            if (confLevel === "recorded" && conf === null) return false;
            if (confLevel === "missing" && conf !== null) return false;
          }
          if (confMin !== null && (conf === null || conf < confMin)) return false;
          if (confMax !== null && (conf === null || conf > confMax)) return false;

          const tok = getTokenMetricValue(item, tokMetric);
          if (tokLevel !== "all") {
            if (tokLevel === "zero" && tok !== 0) return false;
            if (tokLevel === "low" && !(tok > 0 && tok < 2000)) return false;
            if (tokLevel === "medium" && !(tok >= 2000 && tok <= 10000)) return false;
            if (tokLevel === "high" && !(tok > 10000)) return false;
          }
          if (tokMin !== null && tok < tokMin) return false;
          if (tokMax !== null && tok > tokMax) return false;

          const lat = Number(item.total_latency_ms) || 0;
          if (latMin !== null && lat < latMin) return false;
          if (latMax !== null && lat > latMax) return false;

          const gRatioRaw = Number(item.grounded_ratio);
          const gRatio = Number.isFinite(gRatioRaw) ? gRatioRaw : 1.0;
          if (groundMin !== null && gRatio < groundMin) return false;
          if (groundMax !== null && gRatio > groundMax) return false;

          const stCount = Number(item.step_count) || 0;
          if (stepsMin !== null && stCount < stepsMin) return false;
          if (stepsMax !== null && stCount > stepsMax) return false;

          if (warnOnly && !(Number(item.security_warning_count) > 0 || item.blocked_by_security_guard)) return false;
          if (fbOnly && !(Array.isArray(item.fallbacks_used) && item.fallbacks_used.length > 0)) return false;
          if (retriesOnly && !(Number(item.retries_total) > 0)) return false;
          if (gateOnly && !(Number(item.confidence_gate_triggers) > 0)) return false;
          if (oosOnly && !item.out_of_scope) return false;
          if (blockedOnly && !item.blocked_by_security_guard) return false;

          if (q) {
            const modelsUsed = Array.isArray(item.models_used) ? item.models_used.join(" ") : "";
            const toolsUsed = Array.isArray(item.tools_used) ? item.tools_used.join(" ") : "";
            const hay = (
              String(item.run_id || "") + " " +
              String(item.query || "") + " " +
              String(item.provider || "") + " " +
              String(item.model || "") + " " +
              modelsUsed + " " +
              toolsUsed
            ).toLowerCase();
            if (!hay.includes(q)) return false;
          }
          return true;
        });

        filtered.sort(function (a, b) {
          return compareTraces(a, b, sortVal, tokMetric);
        });

        const activeChips = getActiveFilterDescriptors();
        els.activeFilterChips.replaceChildren();
        for (const chipDef of activeChips) {
          const chipBtn = document.createElement("button");
          chipBtn.type = "button";
          chipBtn.className = "filter-chip";
          chipBtn.title = "Click to remove filter";
          chipBtn.textContent = chipDef.label + " ×";
          chipBtn.addEventListener("click", function () {
            chipDef.clear();
            renderSidebar();
          });
          els.activeFilterChips.appendChild(chipBtn);
        }
        if (activeChips.length > 0) {
          els.activeFilterCount.hidden = false;
          els.activeFilterCount.textContent = String(activeChips.length);
        } else {
          els.activeFilterCount.hidden = true;
          els.activeFilterCount.textContent = "0";
        }
        els.resetFiltersBtn.disabled = activeChips.length === 0 && sortVal === "created_desc";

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

          const toolsLabel = Array.isArray(item.tools_used) && item.tools_used.length > 0
            ? item.tools_used.join(", ")
            : "no tools";
          const metaLineText = (item.model || item.provider || "n/a") + " · " + toolsLabel;
          const metaLine = el("div", "run-item-meta", metaLineText);
          metaLine.title = metaLineText;
          btn.appendChild(metaLine);

          const badges = el("div", "run-item-badges");
          badges.appendChild(el("span", "badge badge-info", item.mode || "unknown"));
          badges.appendChild(el("span", "badge badge-slate", String(item.step_count || 0) + " steps"));
          const ratioPct = Math.round((Number(item.grounded_ratio) || 0) * 100);
          badges.appendChild(el("span", groundedBadgeClass(item.grounded_ratio), ratioPct + "% grounded"));

          const confVal = getOptionalConfidence(item);
          badges.appendChild(
            el("span", confidenceBadgeClass(confVal), confVal !== null ? ("Conf " + confVal.toFixed(2)) : "Conf n/a")
          );

          const inTok = Number(item.total_input_tokens) || 0;
          const outTok = Number(item.total_output_tokens) || 0;
          const totTok = getTokenMetricValue(item, "total");
          const tokBadge = el("span", "badge badge-slate", formatShortTokens(totTok));
          tokBadge.title = "In: " + inTok.toLocaleString() + " | Out: " + outTok.toLocaleString() + " | Total: " + totTok.toLocaleString();
          badges.appendChild(tokBadge);

          badges.appendChild(el("span", "badge badge-slate", formatShortLatency(item.total_latency_ms)));

          if (Number(item.confidence_gate_triggers) > 0) {
            badges.appendChild(el("span", "badge badge-purple", "Gate x" + item.confidence_gate_triggers));
          }
          if (Number(item.retries_total) > 0) {
            badges.appendChild(el("span", "badge badge-warn", "Retries x" + item.retries_total));
          }
          if (Array.isArray(item.fallbacks_used) && item.fallbacks_used.length > 0) {
            badges.appendChild(el("span", "badge badge-warn", "Fallback x" + item.fallbacks_used.length));
          }
          if (Number(item.security_warning_count) > 0 || item.blocked_by_security_guard) {
            const wCount = Number(item.security_warning_count) || 1;
            badges.appendChild(el("span", "badge badge-err", "Warning (" + wCount + ")"));
          }
          if (item.grounding_audit_status === "passed") {
            badges.appendChild(el("span", "badge badge-ok", "Audit Pass"));
          } else if (item.grounding_audit_status === "failed") {
            badges.appendChild(el("span", "badge badge-err", "Audit Fail"));
          }
          if (item.grounding_revised) {
            badges.appendChild(el("span", "badge badge-info", "Revised"));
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
          { href: "#section-answer", label: "Final Answer & Citations" },
          { href: "#section-timeline", label: "Timeline (" + steps.length + " steps)" },
          { href: "#section-evidence", label: "Evidence (" + masterEvidence.length + " items)" }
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

        // 7. Grounding Audit (conditional)
        if (metadata.grounding_audit && typeof metadata.grounding_audit === "object") {
          const ga = metadata.grounding_audit;
          const mAudit = el("div", "metric-box");
          mAudit.appendChild(el("div", "metric-label", "Grounding Audit"));
          const passed = Boolean(ga.passed);
          mAudit.appendChild(
            el("div", "metric-value", (passed ? "PASSED" : "FAILED") + (metadata.grounding_revised ? " (Auto-revised)" : ""))
          );
          const sup = Number(ga.supported_claims) || 0;
          const tot = Number(ga.total_claims) || 0;
          const sRatio = ga.support_ratio !== undefined && ga.support_ratio !== null
            ? Number(ga.support_ratio).toFixed(2)
            : "n/a";
          mAudit.appendChild(
            el("div", "metric-sub", "Claims: " + sup + "/" + tot + " supported | Ratio: " + sRatio)
          );
          metricsGrid.appendChild(mAudit);
        }

        overviewCard.appendChild(metricsGrid);
        els.mainPane.appendChild(overviewCard);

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
          populateDynamicFilterOptions(state.allTraces);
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
      els.sortSelect.addEventListener("change", renderSidebar);
      els.toggleMetaBtn.addEventListener("click", function () {
        const isHidden = !els.metaPanel.hidden;
        els.metaPanel.hidden = isHidden;
        els.toggleMetaBtn.setAttribute("aria-expanded", String(!isHidden));
        els.toggleMetaBtn.classList.toggle("btn-active", !isHidden);
      });
      els.resetFiltersBtn.addEventListener("click", resetAllFilters);

      els.confidenceLevelFilter.addEventListener("change", function () {
        if (els.confidenceLevelFilter.value !== "all") {
          els.confidenceMin.value = "";
          els.confidenceMax.value = "";
        }
        renderSidebar();
      });
      els.confidenceMin.addEventListener("input", function () {
        if (els.confidenceMin.value.trim() !== "") {
          els.confidenceLevelFilter.value = "all";
        }
        renderSidebar();
      });
      els.confidenceMax.addEventListener("input", function () {
        if (els.confidenceMax.value.trim() !== "") {
          els.confidenceLevelFilter.value = "all";
        }
        renderSidebar();
      });

      els.tokenMetricFilter.addEventListener("change", renderSidebar);
      els.tokenLevelFilter.addEventListener("change", function () {
        if (els.tokenLevelFilter.value !== "all") {
          els.tokensMin.value = "";
          els.tokensMax.value = "";
        }
        renderSidebar();
      });
      els.tokensMin.addEventListener("input", function () {
        if (els.tokensMin.value.trim() !== "") {
          els.tokenLevelFilter.value = "all";
        }
        renderSidebar();
      });
      els.tokensMax.addEventListener("input", function () {
        if (els.tokensMax.value.trim() !== "") {
          els.tokenLevelFilter.value = "all";
        }
        renderSidebar();
      });

      els.latencyMin.addEventListener("input", renderSidebar);
      els.latencyMax.addEventListener("input", renderSidebar);
      els.groundedMin.addEventListener("input", renderSidebar);
      els.groundedMax.addEventListener("input", renderSidebar);
      els.stepsMin.addEventListener("input", renderSidebar);
      els.stepsMax.addEventListener("input", renderSidebar);

      els.providerFilter.addEventListener("change", renderSidebar);
      els.modelFilter.addEventListener("change", renderSidebar);
      els.toolFilter.addEventListener("change", renderSidebar);
      els.originFilter.addEventListener("change", renderSidebar);
      els.auditFilter.addEventListener("change", renderSidebar);

      els.warningsOnly.addEventListener("change", renderSidebar);
      els.fallbacksOnly.addEventListener("change", renderSidebar);
      els.retriesOnly.addEventListener("change", renderSidebar);
      els.confidenceGateOnly.addEventListener("change", renderSidebar);
      els.outOfScopeOnly.addEventListener("change", renderSidebar);
      els.blockedOnly.addEventListener("change", renderSidebar);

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
    allow_reuse_address = sys.platform != "win32"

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
            params = parse_qs(parsed.query, keep_blank_values=False)
            try:
                traces = self.server.repository.list_traces(params or None)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, traces)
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

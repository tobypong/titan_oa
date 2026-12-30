"""SQLite + JSON persistence for research agent run traces."""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
from typing import Any

from research_agent.models import RunTrace

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    query TEXT NOT NULL,
    mode TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    created_at TEXT NOT NULL,
    total_latency_ms REAL NOT NULL,
    status TEXT NOT NULL,
    out_of_scope INTEGER NOT NULL,
    grounded_ratio REAL NOT NULL,
    total_citations INTEGER NOT NULL,
    final_answer TEXT NOT NULL,
    trace_json_path TEXT NOT NULL,
    metadata_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    step_index INTEGER NOT NULL,
    reasoning TEXT NOT NULL,
    decision TEXT NOT NULL,
    latency_ms REAL NOT NULL,
    FOREIGN KEY(run_id) REFERENCES runs(run_id)
);

CREATE TABLE IF NOT EXISTS tool_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    step_index INTEGER NOT NULL,
    tool_name TEXT NOT NULL,
    canonical_key TEXT NOT NULL,
    arguments_json TEXT NOT NULL,
    success INTEGER NOT NULL,
    summary TEXT NOT NULL,
    error TEXT,
    error_type TEXT,
    latency_ms REAL NOT NULL,
    retries INTEGER NOT NULL,
    fallback_used INTEGER NOT NULL,
    fallback_from TEXT,
    evidence_count INTEGER NOT NULL,
    raw_payload_json TEXT,
    FOREIGN KEY(run_id) REFERENCES runs(run_id)
);
"""


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class TraceStore:
    """Persists full RunTrace objects to JSON files and an indexed SQLite database."""

    def __init__(self, traces_dir: str | Path = "traces") -> None:
        self.traces_dir = Path(traces_dir)
        self.traces_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.traces_dir / "traces.db"
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with closing(self._connect()) as conn:
            with conn:
                conn.executescript(_SCHEMA_SQL)

    def save_trace(self, trace: RunTrace) -> Path:
        """Persist RunTrace to <traces_dir>/<run_id>.json and SQLite tables."""
        json_path = self.traces_dir / f"{trace.run_id}.json"
        trace_dict = trace.to_dict()
        json_path.write_text(
            json.dumps(trace_dict, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

        out_of_scope = 1 if (trace.metadata.get("out_of_scope") or trace.status == "refused") else 0
        grounded_ratio = (
            float(trace.citation_verification.grounded_ratio)
            if trace.citation_verification is not None
            else 1.0
        )
        total_citations = (
            int(trace.citation_verification.total_citations)
            if trace.citation_verification is not None
            else 0
        )
        metadata_json = json.dumps(trace.metadata or {}, ensure_ascii=False)

        with closing(self._connect()) as conn:
            with conn:
                conn.execute("DELETE FROM tool_calls WHERE run_id = ?", (trace.run_id,))
                conn.execute("DELETE FROM steps WHERE run_id = ?", (trace.run_id,))
                conn.execute(
                    """
                    INSERT OR REPLACE INTO runs (
                        run_id, query, mode, provider, model, created_at,
                        total_latency_ms, status, out_of_scope, grounded_ratio,
                        total_citations, final_answer, trace_json_path, metadata_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        trace.run_id,
                        trace.query,
                        trace.mode,
                        trace.provider,
                        trace.model,
                        trace.created_at,
                        float(trace.total_latency_ms),
                        trace.status,
                        out_of_scope,
                        grounded_ratio,
                        total_citations,
                        trace.final_answer,
                        str(json_path),
                        metadata_json,
                    ),
                )

                for step in trace.steps:
                    conn.execute(
                        """
                        INSERT INTO steps (run_id, step_index, reasoning, decision, latency_ms)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            trace.run_id,
                            int(step.step_index),
                            step.reasoning,
                            step.decision,
                            float(step.latency_ms),
                        ),
                    )

                    if step.tool_call is not None or step.tool_result is not None:
                        tc = step.tool_call
                        tr = step.tool_result
                        tool_name = (
                            tr.tool_name if tr is not None else (tc.tool_name if tc is not None else "")
                        )
                        canonical_key = tr.canonical_key if tr is not None else ""
                        arguments_json = json.dumps(
                            tc.arguments if tc is not None else {},
                            ensure_ascii=False,
                        )
                        success = 1 if (tr is not None and tr.success) else 0
                        summary = (
                            tr.summary
                            if tr is not None
                            else ("Duplicate tool call blocked" if step.decision == "duplicate_blocked" else "")
                        )
                        error = tr.error if tr is not None else None
                        error_type = tr.error_type if tr is not None else None
                        tc_latency = float(tr.latency_ms) if tr is not None else 0.0
                        retries = int(tr.retries) if tr is not None else 0
                        fallback_used = 1 if (tr is not None and tr.fallback_used) else 0
                        fallback_from = tr.fallback_from if tr is not None else None
                        evidence_count = len(tr.evidence) if tr is not None else 0
                        raw_payload_json = (
                            json.dumps(tr.raw_payload, ensure_ascii=False)
                            if tr is not None and tr.raw_payload is not None
                            else None
                        )

                        conn.execute(
                            """
                            INSERT INTO tool_calls (
                                run_id, step_index, tool_name, canonical_key, arguments_json,
                                success, summary, error, error_type, latency_ms, retries,
                                fallback_used, fallback_from, evidence_count, raw_payload_json
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                trace.run_id,
                                int(step.step_index),
                                tool_name,
                                canonical_key,
                                arguments_json,
                                success,
                                summary,
                                error,
                                error_type,
                                tc_latency,
                                retries,
                                fallback_used,
                                fallback_from,
                                evidence_count,
                                raw_payload_json,
                            ),
                        )

        return json_path

    def list_traces(self, limit: int = 20) -> list[dict[str, Any]]:
        """List recent traces ordered newest-first."""
        safe_limit = max(1, int(limit))
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT run_id, query, mode, provider, model, created_at,
                       total_latency_ms, status, out_of_scope, grounded_ratio,
                       total_citations, trace_json_path, metadata_json
                FROM runs
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()

        results: list[dict[str, Any]] = []
        for row in rows:
            try:
                metadata = json.loads(row["metadata_json"]) if row["metadata_json"] else {}
            except (json.JSONDecodeError, ValueError):
                metadata = {}
            results.append(
                {
                    "run_id": row["run_id"],
                    "query": row["query"],
                    "mode": row["mode"],
                    "provider": row["provider"],
                    "model": row["model"],
                    "created_at": row["created_at"],
                    "total_latency_ms": row["total_latency_ms"],
                    "status": row["status"],
                    "out_of_scope": bool(row["out_of_scope"]),
                    "grounded_ratio": row["grounded_ratio"],
                    "total_citations": row["total_citations"],
                    "trace_json_path": row["trace_json_path"],
                    "metadata": metadata,
                }
            )
        return results

    def get_trace(self, run_id: str) -> dict[str, Any] | None:
        """Retrieve a full trace dict by exact run_id or unique prefix."""
        lookup = (run_id or "").strip()
        if not lookup:
            return None

        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM runs WHERE run_id = ?",
                (lookup,),
            ).fetchone()

            if row is None:
                pattern = f"{_escape_like(lookup)}%"
                matches = conn.execute(
                    "SELECT * FROM runs WHERE run_id LIKE ? ESCAPE '\\'",
                    (pattern,),
                ).fetchall()
                if len(matches) != 1:
                    return None
                row = matches[0]

            matched_id = str(row["run_id"])
            stored_json_path = Path(str(row["trace_json_path"]))
            local_json_path = self.traces_dir / f"{matched_id}.json"
            for candidate in (local_json_path, stored_json_path):
                if candidate.is_file():
                    try:
                        return json.loads(candidate.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError, ValueError):
                        break

            # Fallback reconstruction from SQLite tables if JSON file is missing/corrupt
            step_rows = conn.execute(
                "SELECT * FROM steps WHERE run_id = ? ORDER BY id ASC",
                (matched_id,),
            ).fetchall()
            tc_rows = conn.execute(
                "SELECT * FROM tool_calls WHERE run_id = ? ORDER BY id ASC",
                (matched_id,),
            ).fetchall()

        tc_queue_by_step: dict[int, list[sqlite3.Row]] = {}
        for tc_row in tc_rows:
            s_idx = int(tc_row["step_index"])
            tc_queue_by_step.setdefault(s_idx, []).append(tc_row)

        steps_out: list[dict[str, Any]] = []
        for s_row in step_rows:
            s_idx = int(s_row["step_index"])
            decision = str(s_row["decision"])
            tc_entry: dict[str, Any] | None = None
            tr_entry: dict[str, Any] | None = None

            queue = tc_queue_by_step.get(s_idx)
            if queue and decision in {"call_tool", "duplicate_blocked"}:
                tc_row = queue.pop(0)
                try:
                    args_dict = json.loads(tc_row["arguments_json"]) if tc_row["arguments_json"] else {}
                except (json.JSONDecodeError, ValueError):
                    args_dict = {}
                tc_entry = {
                    "tool_name": tc_row["tool_name"],
                    "arguments": args_dict,
                }
                if decision == "call_tool":
                    try:
                        raw_payload = (
                            json.loads(tc_row["raw_payload_json"])
                            if tc_row["raw_payload_json"]
                            else None
                        )
                    except (json.JSONDecodeError, ValueError):
                        raw_payload = None
                    tr_entry = {
                        "tool_name": tc_row["tool_name"],
                        "canonical_key": tc_row["canonical_key"],
                        "success": bool(tc_row["success"]),
                        "summary": tc_row["summary"],
                        "evidence": [],
                        "raw_payload": raw_payload,
                        "error": tc_row["error"],
                        "error_type": tc_row["error_type"],
                        "latency_ms": tc_row["latency_ms"],
                        "retries": tc_row["retries"],
                        "fallback_used": bool(tc_row["fallback_used"]),
                        "fallback_from": tc_row["fallback_from"],
                    }

            steps_out.append(
                {
                    "step_index": s_idx,
                    "reasoning": s_row["reasoning"],
                    "decision": decision,
                    "tool_call": tc_entry,
                    "tool_result": tr_entry,
                    "latency_ms": s_row["latency_ms"],
                }
            )

        try:
            metadata = json.loads(row["metadata_json"]) if row["metadata_json"] else {}
        except (json.JSONDecodeError, ValueError):
            metadata = {}

        return {
            "run_id": matched_id,
            "query": row["query"],
            "mode": row["mode"],
            "provider": row["provider"],
            "model": row["model"],
            "created_at": row["created_at"],
            "total_latency_ms": row["total_latency_ms"],
            "steps": steps_out,
            "final_answer": row["final_answer"],
            "citation_verification": {
                "total_citations": row["total_citations"],
                "valid_citations": [],
                "invalid_citations": [],
                "uncited_evidence_ids": [],
                "grounded_ratio": row["grounded_ratio"],
                "warnings": [],
            },
            "status": row["status"],
            "metadata": metadata,
        }

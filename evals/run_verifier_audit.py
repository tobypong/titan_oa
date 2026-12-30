"""Offline/live claim-level grounding audit runner over saved reference outputs."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable, Sequence

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from research_agent.config import Config, load_config, sanitize_secrets
from research_agent.llm.base import LLMError, LLMProvider
from research_agent.llm.factory import create_llm_provider, resolve_provider_name
from research_agent.models import EvidenceItem
from research_agent.tracing import TraceStore
from research_agent.verifier import GroundingAuditResult, GroundingVerifier

_SOURCE_BULLET_RE = re.compile(
    r"^\s*(?:[-*]|\d+\.)\s*(?:\[(\d{1,2})\])?\s*(.+?)\s*$"
)
_URL_RE = re.compile(r"https?://[^\s<>\"']+")
_TRANSIENT_ERRORS = frozenset({"http_429", "http_5xx", "timeout", "network_error"})


def _configure_stdio_utf8() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def _evidence_from_raw(raw: Any, default_id: str = "") -> EvidenceItem | None:
    if isinstance(raw, EvidenceItem):
        return raw
    if not isinstance(raw, dict):
        return None
    meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    return EvidenceItem(
        id=str(raw.get("id") or default_id),
        source_type=str(raw.get("source_type") or "unknown"),
        title=str(raw.get("title") or ""),
        url=str(raw.get("url") or ""),
        snippet=str(raw.get("snippet") or ""),
        identifier=str(raw.get("identifier") or ""),
        published_date=raw.get("published_date"),
        metadata=dict(meta),
    )


def _evidence_from_trace_dict(trace_dict: dict[str, Any]) -> list[EvidenceItem]:
    """Reconstruct compacted EvidenceItem list matching final [1]..[K] citations."""
    collected_by_id: dict[str, EvidenceItem] = {}
    ordered_items: list[EvidenceItem] = []

    steps = trace_dict.get("steps")
    if isinstance(steps, list):
        for step in steps:
            if not isinstance(step, dict):
                continue
            tr = step.get("tool_result")
            if not isinstance(tr, dict):
                continue
            raw_ev_list = tr.get("evidence")
            if not isinstance(raw_ev_list, list):
                continue
            for raw_ev in raw_ev_list:
                item = _evidence_from_raw(raw_ev)
                if item is None:
                    continue
                if item.id and item.id not in collected_by_id:
                    collected_by_id[item.id] = item
                    ordered_items.append(item)
                elif not item.id:
                    ordered_items.append(item)

    metadata = trace_dict.get("metadata") if isinstance(trace_dict.get("metadata"), dict) else {}
    used_ids = metadata.get("used_evidence_ids")
    if isinstance(used_ids, list) and used_ids:
        remapped: list[EvidenceItem] = []
        for new_idx, orig_id in enumerate(used_ids, start=1):
            orig = collected_by_id.get(str(orig_id))
            if orig is not None:
                remapped.append(
                    EvidenceItem(
                        id=str(new_idx),
                        source_type=orig.source_type,
                        title=orig.title,
                        url=orig.url,
                        snippet=orig.snippet,
                        identifier=orig.identifier,
                        published_date=orig.published_date,
                        metadata=dict(orig.metadata),
                    )
                )
        if remapped:
            return remapped

    return ordered_items


def _parse_sources_fallback(answer: str) -> list[EvidenceItem]:
    """Fallback reconstruction from ## Sources lines if trace/evidence is unavailable."""
    text = answer or ""
    match = re.search(r"(?im)^##\s+Sources\s*$", text)
    if match is None:
        return []

    body = text[match.end() :]
    next_h2 = re.search(r"(?m)^##\s+", body)
    if next_h2 is not None:
        body = body[: next_h2.start()]

    items: list[EvidenceItem] = []
    for idx, line in enumerate(body.splitlines(), start=1):
        m = _SOURCE_BULLET_RE.match(line)
        if not m:
            continue
        cit_id = m.group(1) or str(idx)
        rest = m.group(2).strip()
        if rest.lower().startswith("no sources") or rest.lower().startswith("no external"):
            continue
        url_m = _URL_RE.search(rest)
        url = url_m.group(0).rstrip(".,;:") if url_m else ""
        items.append(
            EvidenceItem(
                id=cit_id,
                source_type="source_bullet",
                title=rest,
                url=url,
                snippet=rest,
            )
        )
    return items


def _load_trace_for_record(
    record: dict[str, Any],
    *,
    traces_dir: str | Path | None = None,
    sample_traces: dict[str, str] | None = None,
    root_dir: Path = ROOT_DIR,
) -> dict[str, Any] | None:
    run_id = str(record.get("run_id") or "").strip()
    qid = str(record.get("id") or "").strip()

    if sample_traces and qid in sample_traces:
        candidate = Path(sample_traces[qid])
        if not candidate.is_absolute():
            candidate = root_dir / candidate
        if candidate.is_file():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except (OSError, json.JSONDecodeError, ValueError):
                pass

    if run_id:
        if traces_dir is not None:
            t_path = Path(traces_dir)
            json_file = t_path / f"{run_id}.json"
            if json_file.is_file():
                try:
                    data = json.loads(json_file.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        return data
                except (OSError, json.JSONDecodeError, ValueError):
                    pass
            if (t_path / "traces.db").is_file():
                store = TraceStore(t_path)
                found = store.get_trace(run_id)
                if isinstance(found, dict):
                    return found

        sample_dir = root_dir / "outputs" / "sample_traces"
        if sample_dir.is_dir():
            for sample_file in sorted(sample_dir.glob(f"*_{run_id}.json")):
                try:
                    data = json.loads(sample_file.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        return data
                except (OSError, json.JSONDecodeError, ValueError):
                    pass

    return None


def reconstruct_evidence(
    record: dict[str, Any],
    *,
    traces_dir: str | Path | None = None,
    sample_traces: dict[str, str] | None = None,
    root_dir: Path = ROOT_DIR,
) -> list[EvidenceItem]:
    """Reconstruct EvidenceItems from embedded evidence, TraceStore/JSON, or ## Sources fallback."""
    raw_ev = record.get("evidence")
    if isinstance(raw_ev, list) and raw_ev:
        items: list[EvidenceItem] = []
        for idx, entry in enumerate(raw_ev, start=1):
            ev = _evidence_from_raw(entry, default_id=str(idx))
            if ev is not None:
                items.append(ev)
        if items:
            return items

    trace_dict = _load_trace_for_record(
        record,
        traces_dir=traces_dir,
        sample_traces=sample_traces,
        root_dir=root_dir,
    )
    if trace_dict is not None:
        items = _evidence_from_trace_dict(trace_dict)
        if items:
            return items

    return _parse_sources_fallback(str(record.get("answer") or ""))


def _clone_config_with_provider(
    base: Config,
    provider: str,
    model_override: str | None = None,
) -> Config:
    cfg = Config(
        llm_provider=provider,
        gemini_api_key=base.gemini_api_key,
        gemini_model=base.gemini_model,
        gemini_fallback_model=base.gemini_fallback_model,
        groq_api_key=base.groq_api_key,
        groq_model=base.groq_model,
        ollama_base_url=base.ollama_base_url,
        ollama_model=base.ollama_model,
        fred_api_key=base.fred_api_key,
        traces_dir=base.traces_dir,
        http_timeout_s=base.http_timeout_s,
        max_steps=base.max_steps,
        confidence_threshold=base.confidence_threshold,
    )
    if model_override:
        resolved = resolve_provider_name(cfg)
        if resolved == "gemini":
            cfg.gemini_model = model_override
        elif resolved == "groq":
            cfg.groq_model = model_override
        elif resolved == "ollama":
            cfg.ollama_model = model_override
    return cfg


def build_auditor_providers(
    config: Config,
    *,
    requested_provider: str = "auto",
    model_override: str | None = None,
    audited_provider: str = "",
    provider_factory: Callable[[Config], LLMProvider] = create_llm_provider,
) -> tuple[LLMProvider, LLMProvider | None]:
    """Select primary (and optional fallback) LLMProvider, preferring cross-family audit in auto mode."""
    req = (requested_provider or "auto").strip().lower()
    audited = (audited_provider or "").strip().lower()

    if req != "auto":
        primary_cfg = _clone_config_with_provider(config, req, model_override)
        return provider_factory(primary_cfg), None

    # Cross-family preference: when auditing Gemini (or when Groq key is available), prefer Groq first
    prefer_groq = bool(config.groq_api_key) and (audited in {"", "gemini", "ollama"} or bool(config.gemini_api_key))
    if prefer_groq:
        groq_cfg = _clone_config_with_provider(config, "groq", model_override)
        fallback_provider: LLMProvider | None = None
        if config.gemini_api_key:
            gemini_cfg = _clone_config_with_provider(config, "gemini", None)
            try:
                fallback_provider = provider_factory(gemini_cfg)
            except LLMError:
                fallback_provider = None
        try:
            primary_provider = provider_factory(groq_cfg)
            return primary_provider, fallback_provider
        except LLMError:
            if fallback_provider is not None:
                return fallback_provider, None
            raise

    # Otherwise fall back to standard auto resolution (gemini -> groq -> ollama)
    auto_cfg = _clone_config_with_provider(config, "auto", model_override)
    return provider_factory(auto_cfg), None


def _verify_with_retry_and_fallback(
    primary: LLMProvider,
    fallback: LLMProvider | None,
    *,
    query: str,
    answer: str,
    evidence: list[EvidenceItem],
    out_of_scope: bool,
    sleep_fn: Callable[[float], None],
    secrets: tuple[str | None, ...],
) -> tuple[GroundingAuditResult, bool, str | None]:
    verifier = GroundingVerifier(primary)
    last_exc: LLMError | None = None

    for attempt in range(3):
        try:
            res = verifier.verify(query, answer, evidence, out_of_scope=out_of_scope)
            return res, False, None
        except LLMError as exc:
            last_exc = exc
            if exc.error_type in _TRANSIENT_ERRORS and attempt < 2:
                sleep_fn(5.0 * (attempt + 1))
                continue
            break

    if fallback is not None and last_exc is not None:
        reason = sanitize_secrets(
            f"{primary.provider_name} ({last_exc.error_type}): {last_exc}",
            secrets,
        )
        fb_verifier = GroundingVerifier(fallback)
        for attempt in range(3):
            try:
                res = fb_verifier.verify(query, answer, evidence, out_of_scope=out_of_scope)
                return res, True, reason
            except LLMError as exc:
                if exc.error_type in _TRANSIENT_ERRORS and attempt < 2:
                    sleep_fn(5.0 * (attempt + 1))
                    continue
                raise

    assert last_exc is not None
    raise last_exc


def render_grounding_audit_markdown(report: dict[str, Any]) -> str:
    """Render a human-readable Markdown report from a grounding audit report dict."""
    summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}
    results = report.get("results") if isinstance(report.get("results"), list) else []

    lines: list[str] = [
        "# Claim-Level Grounding Audit Report",
        "",
        f"- **Generated At:** `{report.get('generated_at', '')}`",
        f"- **Input Snapshot:** `{report.get('input_path', '')}`",
        f"- **Audited Generator:** `{report.get('audited_provider', 'unknown')}/{report.get('audited_model', 'unknown')}`",
        f"- **Verifier (Auditor):** `{report.get('verifier_provider', 'unknown')}/{report.get('verifier_model', 'unknown')}`",
    ]
    if report.get("fallback_used"):
        lines.append(
            f"- **Cross-Family Fallback Used:** `True` ({report.get('fallback_reason', '')})"
        )

    lines.extend(
        [
            "",
            "## Summary Metrics",
            "",
            f"- **Questions Audited:** {summary.get('total_questions', 0)} "
            f"(Passed: {summary.get('passed_count', 0)}, "
            f"Pass Rate: {summary.get('pass_rate', 0.0):.1%})",
            f"- **Total Claims Extracted:** {summary.get('total_claims', 0)}",
            f"- **Supported Claims:** {summary.get('supported_claims', 0)}",
            f"- **Partially Supported Claims:** {summary.get('partially_supported_claims', 0)}",
            f"- **Unsupported Claims:** {summary.get('unsupported_claims', 0)}",
            f"- **Aggregate Support Ratio:** {summary.get('aggregate_support_ratio', 1.0):.4f}",
            "",
            "## Per-Question Audit Table",
            "",
            "| ID | Category | Run ID | Out of Scope | Claims | Supported | Partial | Unsupported | Support Ratio | Passed | Verifier | Latency (ms) |",
            "|---|---|---|---|---:|---:|---:|---:|---:|:---:|---|---:|",
        ]
    )

    for rec in results:
        audit = rec.get("audit") if isinstance(rec.get("audit"), dict) else {}
        passed_str = "PASS" if audit.get("passed") else "FAIL"
        verifier_str = (
            f"{audit.get('verifier_provider', '')}/{audit.get('verifier_model', '')}"
        ).strip("/")
        lines.append(
            f"| {rec.get('id', '')} | {rec.get('category', '')} | `{rec.get('run_id', '')}` | "
            f"{rec.get('out_of_scope', False)} | {audit.get('total_claims', 0)} | "
            f"{audit.get('supported_claims', 0)} | {audit.get('partially_supported_claims', 0)} | "
            f"{audit.get('unsupported_claims', 0)} | {audit.get('support_ratio', 1.0):.4f} | "
            f"{passed_str} | `{verifier_str or 'n/a'}` | {audit.get('latency_ms', 0.0):.1f} |"
        )

    lines.extend(["", "## Flagged Claims", ""])
    any_flagged = False
    for rec in results:
        audit = rec.get("audit") if isinstance(rec.get("audit"), dict) else {}
        claims = audit.get("claims") if isinstance(audit.get("claims"), list) else []
        flagged = [
            c
            for c in claims
            if isinstance(c, dict) and c.get("verdict") in {"unsupported", "partially_supported"}
        ]
        if not flagged:
            continue
        any_flagged = True
        lines.append(f"### {rec.get('id', '')}: {rec.get('query', '')}")
        lines.append("")
        for c in flagged:
            cited = ", ".join(f"[{cid}]" for cid in (c.get("cited_ids") or [])) or "(none)"
            lines.append(
                f"- **[{str(c.get('verdict', '')).upper()}]** {c.get('claim', '')} "
                f"(cited: {cited}) — {c.get('rationale', '')}"
            )
        lines.append("")

    if not any_flagged:
        lines.append("No unsupported or partially supported claims flagged across audited questions.")
        lines.append("")

    return "\n".join(lines)


def run_audit(
    *,
    input_path: str | Path = "outputs/reference_answers.json",
    provider: str = "auto",
    model: str | None = None,
    out_dir: str | Path = "outputs",
    traces_dir: str | Path | None = None,
    config: Config | None = None,
    provider_factory: Callable[[Config], LLMProvider] = create_llm_provider,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Run claim-level grounding audit over a saved reference snapshot and write reports."""
    in_path = Path(input_path)
    raw_snapshot = json.loads(in_path.read_text(encoding="utf-8"))
    if isinstance(raw_snapshot, dict):
        records = raw_snapshot.get("results") or []
        audited_provider = str(raw_snapshot.get("provider") or "")
        audited_model = str(raw_snapshot.get("model") or "")
        sample_traces = (
            raw_snapshot.get("sample_traces")
            if isinstance(raw_snapshot.get("sample_traces"), dict)
            else None
        )
    elif isinstance(raw_snapshot, list):
        records = raw_snapshot
        audited_provider = ""
        audited_model = ""
        sample_traces = None
    else:
        raise ValueError(f"Unsupported snapshot format in {in_path}")

    cfg = config if config is not None else load_config()
    effective_traces_dir = traces_dir if traces_dir is not None else cfg.traces_dir
    secrets = (cfg.gemini_api_key, cfg.groq_api_key, cfg.fred_api_key)

    if not audited_provider and records and isinstance(records[0], dict):
        audited_provider = str(records[0].get("provider") or "")
    if not audited_model and records and isinstance(records[0], dict):
        audited_model = str(records[0].get("model") or "")

    primary, fallback = build_auditor_providers(
        cfg,
        requested_provider=provider,
        model_override=model,
        audited_provider=audited_provider,
        provider_factory=provider_factory,
    )

    active_primary = primary
    active_fallback = fallback
    any_fallback_used = False
    fallback_reasons: list[str] = []

    audited_records: list[dict[str, Any]] = []
    total_claims = 0
    supported_claims = 0
    partially_supported_claims = 0
    unsupported_claims = 0
    passed_count = 0

    for idx, rec in enumerate(records):
        if not isinstance(rec, dict):
            continue
        qid = str(rec.get("id") or f"Q{idx + 1}")
        query = str(rec.get("query") or "")
        answer = str(rec.get("answer") or "")
        out_of_scope = bool(rec.get("out_of_scope") or rec.get("status") == "refused")

        if idx > 0 and not out_of_scope:
            sleep_fn(2.0)

        evidence = reconstruct_evidence(
            rec,
            traces_dir=effective_traces_dir,
            sample_traces=sample_traces,
        )

        audit_res, switched, fb_reason = _verify_with_retry_and_fallback(
            active_primary,
            active_fallback,
            query=query,
            answer=answer,
            evidence=evidence,
            out_of_scope=out_of_scope,
            sleep_fn=sleep_fn,
            secrets=secrets,
        )
        if switched and active_fallback is not None:
            any_fallback_used = True
            if fb_reason:
                fallback_reasons.append(fb_reason)
            # Stick with working fallback provider for remaining records
            active_primary = active_fallback
            active_fallback = None

        if audit_res.passed:
            passed_count += 1
        total_claims += audit_res.total_claims
        supported_claims += audit_res.supported_claims
        partially_supported_claims += audit_res.partially_supported_claims
        unsupported_claims += audit_res.unsupported_claims

        audited_records.append(
            {
                "id": qid,
                "category": rec.get("category", ""),
                "query": query,
                "run_id": rec.get("run_id", ""),
                "out_of_scope": out_of_scope,
                "evidence_reconstructed_count": len(evidence),
                "audit": audit_res.to_dict(),
            }
        )

    total_questions = len(audited_records)
    aggregate_support_ratio = (
        round(supported_claims / total_claims, 4) if total_claims > 0 else 1.0
    )
    pass_rate = round(passed_count / total_questions, 4) if total_questions > 0 else 1.0

    report: dict[str, Any] = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "input_path": str(in_path),
        "audited_provider": audited_provider,
        "audited_model": audited_model,
        "verifier_provider": active_primary.provider_name,
        "verifier_model": active_primary.model_name,
        "fallback_used": any_fallback_used,
        "fallback_reason": "; ".join(fallback_reasons) if fallback_reasons else None,
        "summary": {
            "total_questions": total_questions,
            "audited_questions": sum(1 for r in audited_records if not r["out_of_scope"]),
            "passed_count": passed_count,
            "pass_rate": pass_rate,
            "total_claims": total_claims,
            "supported_claims": supported_claims,
            "partially_supported_claims": partially_supported_claims,
            "unsupported_claims": unsupported_claims,
            "aggregate_support_ratio": aggregate_support_ratio,
        },
        "results": audited_records,
    }

    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    json_out = out_path / "grounding_audit_report.json"
    md_out = out_path / "grounding_audit_report.md"

    json_out.write_text(
        json.dumps(report, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    md_out.write_text(render_grounding_audit_markdown(report), encoding="utf-8")
    return report


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="evals/run_verifier_audit.py",
        description="Run standalone claim-level grounding verification over saved reference answers.",
    )
    parser.add_argument(
        "--input",
        default="outputs/reference_answers.json",
        help="Path to saved reference answers JSON (default: outputs/reference_answers.json)",
    )
    parser.add_argument(
        "--provider",
        choices=["auto", "groq", "gemini", "ollama"],
        default="auto",
        help="Auditor LLM provider (default: auto, prefers cross-family Groq for Gemini outputs)",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Optional model override for the selected auditor provider",
    )
    parser.add_argument(
        "--out-dir",
        default="outputs",
        help="Output directory for grounding_audit_report.json/.md (default: outputs)",
    )
    parser.add_argument(
        "--traces-dir",
        default=None,
        help="Optional traces directory for reconstructing full evidence items by run_id",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _configure_stdio_utf8()
    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1

    try:
        report = run_audit(
            input_path=args.input,
            provider=args.provider,
            model=args.model,
            out_dir=args.out_dir,
            traces_dir=args.traces_dir,
        )
    except (OSError, ValueError, LLMError) as exc:
        print(f"Grounding audit failed: {exc}", file=sys.stderr)
        return 1

    summary = report["summary"]
    print(
        f"Grounding audit complete ({report['verifier_provider']}/{report['verifier_model']}): "
        f"passed={summary['passed_count']}/{summary['total_questions']}, "
        f"claims={summary['total_claims']} "
        f"(supported={summary['supported_claims']}, partial={summary['partially_supported_claims']}, "
        f"unsupported={summary['unsupported_claims']}), "
        f"support_ratio={summary['aggregate_support_ratio']:.4f}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""arXiv Atom Query API tool."""

from __future__ import annotations

import re
import time
from typing import Any, Callable
import xml.etree.ElementTree as ET

import httpx

from research_agent.models import EvidenceItem, ToolResult
from research_agent.tools.base import BaseTool

ARXIV_API_URL = "https://export.arxiv.org/api/query"
DEFAULT_USER_AGENT = (
    "TitanBankingResearchAgent/1.0 "
    "(https://github.com/tobypong/titan_oa; research-assessment)"
)
VALID_SORT_BY = frozenset({"relevance", "lastUpdatedDate", "submittedDate"})

_ATOM_NS = "{http://www.w3.org/2005/Atom}"
_ARXIV_NS = "{http://arxiv.org/schemas/atom}"
_PREFIX_RE = re.compile(r"(?:^|\s)(?:all|ti|au|abs|cat|co|jr|rn|id):|\b(?:AND|OR|ANDNOT)\b")
_VERSION_SUFFIX_RE = re.compile(r"v\d+$")
_STOP_WORDS = frozenset(
    {"a", "an", "and", "are", "for", "in", "of", "on", "or", "the", "to", "using", "with"}
)


def _format_arxiv_query(raw_query: str) -> str:
    cleaned = " ".join(raw_query.strip().split())
    if not cleaned:
        return ""
    if _PREFIX_RE.search(cleaned):
        return cleaned

    tokens = re.findall(r'"[^"]+"|[A-Za-z0-9\-_+]+', cleaned)
    content_tokens = [t for t in tokens if t.startswith('"') or t.lower() not in _STOP_WORDS]
    selected = content_tokens if content_tokens else tokens
    parts: list[str] = []
    for tok in selected:
        if tok.startswith('"') and tok.endswith('"'):
            parts.append(f"all:{tok}")
        else:
            parts.append(f"all:{tok}")
    return " AND ".join(parts)


def _parse_retry_after(headers: httpx.Headers) -> float | None:
    raw = headers.get("Retry-After")
    if not raw:
        return None
    try:
        return float(raw.strip())
    except ValueError:
        return None


class ArxivTool(BaseTool):
    """Search arXiv academic preprints via the official Atom Query API."""

    name = "arxiv"
    description = (
        "Search arXiv academic research papers (machine learning, quantitative finance, "
        "economics, cryptography, quantum computing) returning IDs, authors, dates, abstracts, and URLs."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Academic search query"},
            "max_results": {
                "type": "integer",
                "default": 5,
                "minimum": 1,
                "maximum": 10,
                "description": "Maximum number of papers to return (1-10)",
            },
            "sort_by": {
                "type": "string",
                "default": "relevance",
                "enum": ["relevance", "lastUpdatedDate", "submittedDate"],
                "description": "arXiv sort order",
            },
        },
        "required": ["query"],
    }

    def __init__(
        self,
        client: httpx.Client | None = None,
        timeout_s: float = 20.0,
        min_interval_s: float = 3.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self.client = client
        self.timeout_s = timeout_s
        self.min_interval_s = max(0.0, float(min_interval_s))
        self.sleep_fn = sleep_fn
        self.clock_fn = clock_fn
        self.user_agent = user_agent
        self._last_request_at: float | None = None

    def _clamp_max_results(self, raw_val: Any) -> int:
        try:
            val = int(raw_val)
        except (TypeError, ValueError):
            val = 5
        return max(1, min(10, val))

    def _normalize_sort_by(self, raw_val: Any) -> str:
        val = str(raw_val or "relevance").strip()
        return val if val in VALID_SORT_BY else "relevance"

    def canonical_key(self, args: dict[str, Any]) -> str:
        safe_args = args if isinstance(args, dict) else {}
        norm_query = " ".join(str(safe_args.get("query") or "").strip().lower().split())
        max_results = self._clamp_max_results(safe_args.get("max_results", 5))
        sort_by = self._normalize_sort_by(safe_args.get("sort_by", "relevance"))
        return f"query={norm_query}|max={max_results}|sort={sort_by}"

    def _respect_rate_limit(self) -> None:
        if self.min_interval_s <= 0 or self._last_request_at is None:
            return
        elapsed = self.clock_fn() - self._last_request_at
        if elapsed < self.min_interval_s:
            self.sleep_fn(self.min_interval_s - elapsed)

    def execute(self, args: dict[str, Any]) -> ToolResult:
        start = time.perf_counter()
        safe_args = args if isinstance(args, dict) else {}
        raw_query = " ".join(str(safe_args.get("query") or "").strip().split())
        max_results = self._clamp_max_results(safe_args.get("max_results", 5))
        sort_by = self._normalize_sort_by(safe_args.get("sort_by", "relevance"))
        canonical = self.canonical_key(safe_args)

        if not raw_query:
            return ToolResult(
                tool_name=self.name,
                canonical_key=canonical,
                success=False,
                summary="arXiv search failed: missing required 'query' parameter.",
                error="query must be a non-empty string",
                error_type="validation_error",
                latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
            )

        formatted_query = _format_arxiv_query(raw_query)
        owns_client = self.client is None
        client = self.client or httpx.Client(
            timeout=self.timeout_s,
            headers={"User-Agent": self.user_agent},
            follow_redirects=True,
        )

        try:
            self._respect_rate_limit()
            self._last_request_at = self.clock_fn()
            try:
                resp = client.get(
                    ARXIV_API_URL,
                    params={
                        "search_query": formatted_query,
                        "start": 0,
                        "max_results": max_results,
                        "sortBy": sort_by,
                        "sortOrder": "descending",
                    },
                    headers={"User-Agent": self.user_agent},
                    timeout=self.timeout_s,
                )
            except httpx.TimeoutException as exc:
                return ToolResult(
                    tool_name=self.name,
                    canonical_key=canonical,
                    success=False,
                    summary=f"arXiv search timed out for '{raw_query}'.",
                    error=f"arXiv request timed out: {exc}",
                    error_type="timeout",
                    latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
                )
            except httpx.HTTPError as exc:
                return ToolResult(
                    tool_name=self.name,
                    canonical_key=canonical,
                    success=False,
                    summary=f"arXiv network error for '{raw_query}'.",
                    error=f"arXiv network error: {exc}",
                    error_type="network_error",
                    latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
                )

            if resp.status_code != 200:
                payload: dict[str, Any] = {"status_code": resp.status_code}
                retry_after = _parse_retry_after(resp.headers)
                if retry_after is not None:
                    payload["retry_after_s"] = retry_after
                if resp.status_code == 429:
                    err_type = "http_429"
                elif 500 <= resp.status_code < 600:
                    err_type = "http_5xx"
                else:
                    err_type = "http_4xx"
                return ToolResult(
                    tool_name=self.name,
                    canonical_key=canonical,
                    success=False,
                    summary=f"arXiv returned HTTP {resp.status_code} for '{raw_query}'.",
                    error=f"arXiv HTTP {resp.status_code}",
                    error_type=err_type,
                    raw_payload=payload,
                    latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
                )

            try:
                root = ET.fromstring(resp.text)
            except ET.ParseError as exc:
                return ToolResult(
                    tool_name=self.name,
                    canonical_key=canonical,
                    success=False,
                    summary="Failed to parse arXiv Atom XML response.",
                    error=f"arXiv XML parse error: {exc}",
                    error_type="parse_error",
                    latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
                )

            entries = root.findall(f"{_ATOM_NS}entry")
            evidence: list[EvidenceItem] = []
            for entry in entries:
                raw_id_url = (entry.findtext(f"{_ATOM_NS}id") or "").strip()
                if "/abs/" in raw_id_url:
                    versioned_id = raw_id_url.split("/abs/", 1)[1].strip()
                else:
                    versioned_id = raw_id_url.rsplit("/", 1)[-1].strip()
                base_id = _VERSION_SUFFIX_RE.sub("", versioned_id)
                if not base_id:
                    continue

                title = " ".join((entry.findtext(f"{_ATOM_NS}title") or "").split())
                abstract = " ".join((entry.findtext(f"{_ATOM_NS}summary") or "").split())
                if len(abstract) > 1200:
                    abstract = abstract[:1197].rstrip() + "..."

                authors: list[str] = []
                for author_el in entry.findall(f"{_ATOM_NS}author"):
                    name = (author_el.findtext(f"{_ATOM_NS}name") or "").strip()
                    if name:
                        authors.append(name)

                published_raw = (entry.findtext(f"{_ATOM_NS}published") or "").strip()
                published_date = published_raw[:10] if len(published_raw) >= 10 else None

                categories: list[str] = []
                for cat_el in entry.findall(f"{_ATOM_NS}category"):
                    term = (cat_el.attrib.get("term") or "").strip()
                    if term:
                        categories.append(term)

                canonical_url = f"https://arxiv.org/abs/{base_id}"
                author_str = ", ".join(authors[:4]) + (" et al." if len(authors) > 4 else "")
                snippet_parts = []
                if author_str:
                    snippet_parts.append(f"Authors: {author_str}")
                if published_date:
                    snippet_parts.append(f"Published: {published_date}")
                if categories:
                    snippet_parts.append(f"Categories: {', '.join(categories[:4])}")
                if abstract:
                    snippet_parts.append(f"Abstract: {abstract}")

                evidence.append(
                    EvidenceItem(
                        id="",
                        source_type="arxiv",
                        title=title or f"arXiv:{base_id}",
                        url=canonical_url,
                        snippet=" | ".join(snippet_parts),
                        identifier=base_id,
                        published_date=published_date,
                        metadata={
                            "arxiv_id": base_id,
                            "versioned_id": versioned_id,
                            "authors": authors,
                            "categories": categories,
                            "abstract": abstract,
                        },
                    )
                )

            if not evidence:
                return ToolResult(
                    tool_name=self.name,
                    canonical_key=canonical,
                    success=False,
                    summary=f"No arXiv papers found for '{raw_query}'.",
                    error=f"No arXiv entries matched '{formatted_query}'",
                    error_type="not_found",
                    raw_payload={"search_query": formatted_query, "count": 0},
                    latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
                )

            return ToolResult(
                tool_name=self.name,
                canonical_key=canonical,
                success=True,
                summary=(
                    f"Retrieved {len(evidence)} arXiv paper(s) for '{raw_query}': "
                    + ", ".join(item.identifier for item in evidence)
                ),
                evidence=evidence,
                raw_payload={
                    "search_query": formatted_query,
                    "sort_by": sort_by,
                    "count": len(evidence),
                },
                latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
            )
        finally:
            if owns_client:
                client.close()

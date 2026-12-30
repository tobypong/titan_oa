"""OpenAlex academic works API tool with Crossref fallback."""

from __future__ import annotations

import html
import json
import re
import time
from typing import Any

import httpx

from research_agent.models import EvidenceItem, ToolResult
from research_agent.tools.base import BaseTool
from research_agent.tools.reliability import FaultInjector

OPENALEX_API_URL = "https://api.openalex.org/works"
CROSSREF_API_URL = "https://api.crossref.org/works"
DEFAULT_USER_AGENT = (
    "TitanBankingResearchAgent/1.0 "
    "(https://github.com/tobypong/titan_oa; mailto:research@titanbanking.example)"
)

VALID_SORT_BY = frozenset({"relevance", "cited_by_count", "publication_date"})

_OPENALEX_SORT_MAP = {
    "relevance": "relevance_score:desc",
    "cited_by_count": "cited_by_count:desc",
    "publication_date": "publication_date:desc",
}

_CROSSREF_SORT_MAP = {
    "relevance": "relevance",
    "cited_by_count": "is-referenced-by-count",
    "publication_date": "published",
}

_DOI_PREFIX_RE = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:)", re.IGNORECASE)
_XML_TAG_RE = re.compile(r"<[^>]+>")
_ARXIV_ID_RE = re.compile(r"arxiv\.org/(?:abs|pdf)/([A-Za-z0-9.\-]+)", re.IGNORECASE)


def reconstruct_abstract(inverted_index: Any) -> str:
    """Reconstruct plain-text abstract from OpenAlex abstract_inverted_index safely."""
    if not isinstance(inverted_index, dict) or not inverted_index:
        return ""

    pairs: list[tuple[int, str]] = []
    for word, positions in inverted_index.items():
        if not isinstance(word, str):
            continue
        clean_word = word.strip()
        if not clean_word or not isinstance(positions, list):
            continue
        for pos in positions:
            if isinstance(pos, int) and not isinstance(pos, bool) and pos >= 0:
                pairs.append((pos, clean_word))

    if not pairs:
        return ""

    pairs.sort(key=lambda item: item[0])
    text = " ".join(" ".join(word for _, word in pairs).split())
    if len(text) > 1200:
        return text[:1197].rstrip() + "..."
    return text


def _strip_jats_xml(text: Any) -> str:
    if not isinstance(text, str) or not text.strip():
        return ""
    cleaned = html.unescape(_XML_TAG_RE.sub(" ", text))
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > 1200:
        return cleaned[:1197].rstrip() + "..."
    return cleaned


def _normalize_doi(raw_doi: Any) -> str:
    if not isinstance(raw_doi, str):
        return ""
    cleaned = raw_doi.strip()
    if not cleaned:
        return ""
    return _DOI_PREFIX_RE.sub("", cleaned).strip()


def _parse_retry_after(headers: httpx.Headers) -> float | None:
    raw = headers.get("Retry-After")
    if not raw:
        return None
    try:
        return float(raw.strip())
    except ValueError:
        return None


def _http_status_error(status_code: int, headers: httpx.Headers) -> tuple[str, dict[str, Any]]:
    payload: dict[str, Any] = {"status_code": status_code}
    retry_after = _parse_retry_after(headers)
    if retry_after is not None:
        payload["retry_after_s"] = retry_after
    if status_code == 429:
        return "http_429", payload
    if 500 <= status_code < 600:
        return "http_5xx", payload
    return "http_4xx", payload


def _extract_arxiv_id(work: dict[str, Any]) -> str | None:
    ids = work.get("ids")
    if isinstance(ids, dict):
        raw_arxiv = ids.get("arxiv")
        if isinstance(raw_arxiv, str) and raw_arxiv.strip():
            m = _ARXIV_ID_RE.search(raw_arxiv)
            if m:
                return m.group(1)
            return raw_arxiv.strip().rsplit("/", 1)[-1]

    locations = work.get("locations")
    if isinstance(locations, list):
        for loc in locations:
            if not isinstance(loc, dict):
                continue
            for key in ("landing_page_url", "pdf_url"):
                url_val = loc.get(key)
                if isinstance(url_val, str):
                    m = _ARXIV_ID_RE.search(url_val)
                    if m:
                        return m.group(1)
    return None


def _extract_crossref_date(item: dict[str, Any]) -> str | None:
    for field_name in ("published", "published-print", "published-online", "issued", "created"):
        date_obj = item.get(field_name)
        if not isinstance(date_obj, dict):
            continue
        date_parts = date_obj.get("date-parts")
        if not isinstance(date_parts, list) or not date_parts or not isinstance(date_parts[0], list):
            continue
        parts = date_parts[0]
        if not parts:
            continue
        try:
            year = int(parts[0])
            if len(parts) >= 3:
                return f"{year:04d}-{int(parts[1]):02d}-{int(parts[2]):02d}"
            if len(parts) == 2:
                return f"{year:04d}-{int(parts[1]):02d}"
            return f"{year:04d}"
        except (TypeError, ValueError):
            continue
    return None


class OpenAlexTool(BaseTool):
    """Search OpenAlex (with Crossref fallback) for academic papers and preprints."""

    name = "openalex"
    description = (
        "Search OpenAlex (with Crossref fallback) for academic papers and preprints across "
        "banking, finance, economics, ML, and cryptography, returning titles, authors, "
        "publication dates, DOIs/URLs, citation counts, open-access/arXiv IDs, and abstracts."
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
                "enum": ["relevance", "cited_by_count", "publication_date"],
                "description": "Sort order for OpenAlex works",
            },
        },
        "required": ["query"],
    }

    def __init__(
        self,
        client: httpx.Client | None = None,
        timeout_s: float = 15.0,
        user_agent: str = DEFAULT_USER_AGENT,
        fault_injector: FaultInjector | None = None,
    ) -> None:
        self.client = client
        self.timeout_s = timeout_s
        self.user_agent = user_agent
        self.fault_injector = fault_injector

    def _clamp_max_results(self, raw_val: Any) -> int:
        try:
            val = int(raw_val)
        except (TypeError, ValueError):
            val = 5
        return max(1, min(10, val))

    def _normalize_sort_by(self, raw_val: Any) -> str:
        val = str(raw_val or "relevance").strip()
        if val == "cited_by_count":
            return "cited_by_count"
        if val in {"publication_date", "submittedDate", "lastUpdatedDate"}:
            return "publication_date"
        return "relevance"

    def canonical_key(self, args: dict[str, Any]) -> str:
        safe_args = args if isinstance(args, dict) else {}
        norm_query = " ".join(str(safe_args.get("query") or "").strip().lower().split())
        max_results = self._clamp_max_results(safe_args.get("max_results", 5))
        sort_by = self._normalize_sort_by(safe_args.get("sort_by", "relevance"))
        return f"query={norm_query}|max={max_results}|sort={sort_by}"

    def _fetch_openalex(
        self,
        client: httpx.Client,
        query: str,
        max_results: int,
        sort_by: str,
    ) -> tuple[list[EvidenceItem] | None, str | None, str | None, dict[str, Any] | None]:
        if self.fault_injector is not None:
            fault = self.fault_injector.consume_fault("openalex_api")
            if fault is not None:
                err_map = {
                    "http_503": "http_5xx",
                    "http_429": "http_429",
                    "timeout": "timeout",
                    "network_error": "network_error",
                    "parse_error": "parse_error",
                    "empty_result": "not_found",
                }
                return (
                    None,
                    err_map.get(fault, "network_error"),
                    f"Injected openalex_api fault: {fault}",
                    {"injected_fault": fault},
                )

        headers = {"User-Agent": self.user_agent, "Accept": "application/json"}
        sort_param = _OPENALEX_SORT_MAP.get(sort_by, "relevance_score:desc")
        try:
            resp = client.get(
                OPENALEX_API_URL,
                params={
                    "search": query,
                    "per-page": max_results,
                    "sort": sort_param,
                },
                headers=headers,
                timeout=self.timeout_s,
            )
        except httpx.TimeoutException as exc:
            return None, "timeout", f"OpenAlex request timed out: {exc}", None
        except httpx.HTTPError as exc:
            return None, "network_error", f"OpenAlex network error: {exc}", None

        if resp.status_code != 200:
            err_type, err_payload = _http_status_error(resp.status_code, resp.headers)
            return None, err_type, f"OpenAlex HTTP {resp.status_code}", err_payload

        try:
            data = resp.json()
        except (json.JSONDecodeError, ValueError) as exc:
            return None, "parse_error", f"Failed to parse OpenAlex JSON response: {exc}", None

        if not isinstance(data, dict):
            return None, "parse_error", "OpenAlex JSON response was not an object", None

        raw_works = data.get("results", [])
        if not isinstance(raw_works, list):
            return None, "parse_error", "OpenAlex results field was not a list", None

        evidence: list[EvidenceItem] = []
        for work in raw_works:
            if not isinstance(work, dict):
                continue
            title = " ".join(str(work.get("display_name") or work.get("title") or "").split())
            raw_id = str(work.get("id") or "").strip()
            short_id = raw_id.rsplit("/", 1)[-1].strip() if raw_id else ""
            doi = _normalize_doi(work.get("doi"))

            primary_loc = work.get("primary_location")
            primary_loc = primary_loc if isinstance(primary_loc, dict) else {}
            source_obj = primary_loc.get("source")
            source_obj = source_obj if isinstance(source_obj, dict) else {}
            venue = " ".join(str(source_obj.get("display_name") or "").split()) or None

            open_access = work.get("open_access")
            open_access = open_access if isinstance(open_access, dict) else {}
            oa_url = open_access.get("oa_url")
            oa_url = str(oa_url).strip() if isinstance(oa_url, str) and oa_url.strip() else None

            landing_url = primary_loc.get("landing_page_url")
            landing_url = (
                str(landing_url).strip() if isinstance(landing_url, str) and landing_url.strip() else None
            )

            if doi:
                url = f"https://doi.org/{doi}"
            elif landing_url:
                url = landing_url
            elif oa_url:
                url = oa_url
            else:
                url = raw_id

            if not title and not url:
                continue

            authors: list[str] = []
            authorships = work.get("authorships")
            if isinstance(authorships, list):
                for auth in authorships:
                    if not isinstance(auth, dict):
                        continue
                    author_obj = auth.get("author")
                    if isinstance(author_obj, dict):
                        name = " ".join(str(author_obj.get("display_name") or "").split())
                        if name:
                            authors.append(name)

            pub_date_raw = work.get("publication_date")
            pub_year_raw = work.get("publication_year")
            published_date: str | None = None
            if isinstance(pub_date_raw, str) and pub_date_raw.strip():
                published_date = pub_date_raw.strip()[:10]
            elif isinstance(pub_year_raw, int) and not isinstance(pub_year_raw, bool):
                published_date = f"{pub_year_raw:04d}"

            cited_by_raw = work.get("cited_by_count")
            cited_by_count = (
                cited_by_raw
                if isinstance(cited_by_raw, int) and not isinstance(cited_by_raw, bool)
                else None
            )

            arxiv_id = _extract_arxiv_id(work)
            abstract = reconstruct_abstract(work.get("abstract_inverted_index"))

            topics: list[str] = []
            raw_topics = work.get("topics")
            if isinstance(raw_topics, list):
                for topic in raw_topics[:3]:
                    if isinstance(topic, dict):
                        t_name = " ".join(str(topic.get("display_name") or "").split())
                        if t_name:
                            topics.append(t_name)

            author_str = ", ".join(authors[:4]) + (" et al." if len(authors) > 4 else "")
            snippet_parts: list[str] = []
            if author_str:
                snippet_parts.append(f"Authors: {author_str}")
            if published_date:
                snippet_parts.append(f"Published: {published_date}")
            if venue:
                snippet_parts.append(f"Venue: {venue}")
            if cited_by_count is not None:
                snippet_parts.append(f"Cited by: {cited_by_count}")
            if doi:
                snippet_parts.append(f"DOI: {doi}")
            if arxiv_id:
                snippet_parts.append(f"arXiv: {arxiv_id}")
            if abstract:
                snippet_parts.append(f"Abstract: {abstract}")
            elif topics:
                snippet_parts.append(f"Topics: {', '.join(topics)}")

            identifier = doi or short_id or url
            evidence.append(
                EvidenceItem(
                    id="",
                    source_type="openalex",
                    title=title or identifier,
                    url=url,
                    snippet=" | ".join(snippet_parts),
                    identifier=identifier,
                    published_date=published_date,
                    metadata={
                        "openalex_id": short_id or None,
                        "doi": doi or None,
                        "authors": authors,
                        "venue": venue,
                        "cited_by_count": cited_by_count,
                        "arxiv_id": arxiv_id,
                        "oa_url": oa_url,
                        "abstract": abstract,
                        "topics": topics,
                        "fallback_chain": ["openalex"],
                    },
                )
            )

        if not evidence:
            return None, "not_found", f"OpenAlex returned 0 usable works for '{query}'", {"count": 0}

        return evidence, None, None, None

    def _fetch_crossref(
        self,
        client: httpx.Client,
        query: str,
        max_results: int,
        sort_by: str,
    ) -> tuple[list[EvidenceItem] | None, str | None, str | None, dict[str, Any] | None]:
        headers = {"User-Agent": self.user_agent, "Accept": "application/json"}
        cr_sort = _CROSSREF_SORT_MAP.get(sort_by, "relevance")
        try:
            resp = client.get(
                CROSSREF_API_URL,
                params={
                    "query": query,
                    "rows": max_results,
                    "sort": cr_sort,
                    "order": "desc",
                },
                headers=headers,
                timeout=self.timeout_s,
            )
        except httpx.TimeoutException as exc:
            return None, "timeout", f"Crossref request timed out: {exc}", None
        except httpx.HTTPError as exc:
            return None, "network_error", f"Crossref network error: {exc}", None

        if resp.status_code != 200:
            err_type, err_payload = _http_status_error(resp.status_code, resp.headers)
            return None, err_type, f"Crossref HTTP {resp.status_code}", err_payload

        try:
            data = resp.json()
        except (json.JSONDecodeError, ValueError) as exc:
            return None, "parse_error", f"Failed to parse Crossref JSON response: {exc}", None

        message = data.get("message") if isinstance(data, dict) else None
        raw_items = message.get("items") if isinstance(message, dict) else None
        if not isinstance(raw_items, list):
            return None, "parse_error", "Crossref message.items field was not a list", None

        evidence: list[EvidenceItem] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            titles = item.get("title")
            title = ""
            if isinstance(titles, list) and titles:
                title = " ".join(str(titles[0] or "").split())

            doi = _normalize_doi(item.get("DOI"))
            raw_url = str(item.get("URL") or "").strip()
            url = f"https://doi.org/{doi}" if doi else raw_url
            if not title and not url:
                continue

            authors: list[str] = []
            raw_authors = item.get("author")
            if isinstance(raw_authors, list):
                for auth in raw_authors:
                    if not isinstance(auth, dict):
                        continue
                    given = str(auth.get("given") or "").strip()
                    family = str(auth.get("family") or "").strip()
                    full = " ".join(part for part in (given, family) if part)
                    if not full:
                        full = str(auth.get("name") or "").strip()
                    if full:
                        authors.append(full)

            published_date = _extract_crossref_date(item)
            containers = item.get("container-title")
            venue = (
                " ".join(str(containers[0] or "").split()) or None
                if isinstance(containers, list) and containers
                else None
            )
            cited_raw = item.get("is-referenced-by-count")
            cited_by_count = (
                cited_raw
                if isinstance(cited_raw, int) and not isinstance(cited_raw, bool)
                else None
            )
            abstract = _strip_jats_xml(item.get("abstract"))

            author_str = ", ".join(authors[:4]) + (" et al." if len(authors) > 4 else "")
            snippet_parts: list[str] = []
            if author_str:
                snippet_parts.append(f"Authors: {author_str}")
            if published_date:
                snippet_parts.append(f"Published: {published_date}")
            if venue:
                snippet_parts.append(f"Venue: {venue}")
            if cited_by_count is not None:
                snippet_parts.append(f"Cited by: {cited_by_count}")
            if doi:
                snippet_parts.append(f"DOI: {doi}")
            if abstract:
                snippet_parts.append(f"Abstract: {abstract}")

            identifier = doi or url
            evidence.append(
                EvidenceItem(
                    id="",
                    source_type="crossref",
                    title=title or identifier,
                    url=url,
                    snippet=" | ".join(snippet_parts),
                    identifier=identifier,
                    published_date=published_date,
                    metadata={
                        "doi": doi or None,
                        "authors": authors,
                        "venue": venue,
                        "cited_by_count": cited_by_count,
                        "abstract": abstract,
                        "fallback_chain": ["openalex", "crossref"],
                    },
                )
            )

        if not evidence:
            return None, "not_found", f"Crossref returned 0 usable works for '{query}'", {"count": 0}

        return evidence, None, None, None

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
                summary="OpenAlex search failed: missing required 'query' parameter.",
                error="query must be a non-empty string",
                error_type="validation_error",
                latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
            )

        owns_client = self.client is None
        client = self.client or httpx.Client(
            timeout=self.timeout_s,
            headers={"User-Agent": self.user_agent},
            follow_redirects=True,
        )

        try:
            oa_evidence, oa_err_type, oa_err_msg, oa_err_payload = self._fetch_openalex(
                client, raw_query, max_results, sort_by
            )
            if oa_evidence is not None:
                return ToolResult(
                    tool_name=self.name,
                    canonical_key=canonical,
                    success=True,
                    summary=(
                        f"Retrieved {len(oa_evidence)} OpenAlex work(s) for '{raw_query}': "
                        + ", ".join(item.identifier for item in oa_evidence)
                    ),
                    evidence=oa_evidence,
                    raw_payload={
                        "query": raw_query,
                        "sort_by": sort_by,
                        "count": len(oa_evidence),
                        "fallback_chain": ["openalex"],
                    },
                    latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
                )

            cr_evidence, cr_err_type, cr_err_msg, cr_err_payload = self._fetch_crossref(
                client, raw_query, max_results, sort_by
            )
            if cr_evidence is not None:
                return ToolResult(
                    tool_name=self.name,
                    canonical_key=canonical,
                    success=True,
                    summary=(
                        f"Retrieved {len(cr_evidence)} Crossref work(s) via OpenAlex fallback for '{raw_query}': "
                        + ", ".join(item.identifier for item in cr_evidence)
                    ),
                    evidence=cr_evidence,
                    raw_payload={
                        "query": raw_query,
                        "sort_by": sort_by,
                        "count": len(cr_evidence),
                        "fallback_chain": ["openalex", "crossref"],
                        "openalex_error": oa_err_msg,
                        "openalex_error_type": oa_err_type,
                    },
                    latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
                )

            retryable_types = {"http_429", "http_5xx", "timeout", "network_error"}
            chosen_err_type = cr_err_type or oa_err_type or "network_error"
            if chosen_err_type not in retryable_types and oa_err_type in retryable_types:
                chosen_err_type = oa_err_type

            merged_payload: dict[str, Any] = {
                "query": raw_query,
                "fallback_chain": ["openalex", "crossref"],
                "openalex_error": oa_err_msg,
                "openalex_error_type": oa_err_type,
                "crossref_error": cr_err_msg,
                "crossref_error_type": cr_err_type,
            }
            if isinstance(oa_err_payload, dict) and "retry_after_s" in oa_err_payload:
                merged_payload["retry_after_s"] = oa_err_payload["retry_after_s"]
            if isinstance(cr_err_payload, dict) and "retry_after_s" in cr_err_payload:
                merged_payload["retry_after_s"] = cr_err_payload["retry_after_s"]

            return ToolResult(
                tool_name=self.name,
                canonical_key=canonical,
                success=False,
                summary=f"OpenAlex and Crossref searches failed for '{raw_query}'.",
                error=f"OpenAlex error: {oa_err_msg}; Crossref error: {cr_err_msg}",
                error_type=chosen_err_type,
                raw_payload=merged_payload,
                latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
            )
        finally:
            if owns_client:
                client.close()

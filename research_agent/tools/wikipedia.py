"""Wikipedia MediaWiki Action API + REST v1 summary tool."""

from __future__ import annotations

import html
import json
import re
import time
from typing import Any
from urllib.parse import quote

import httpx

from research_agent.models import EvidenceItem, ToolResult
from research_agent.tools.base import BaseTool

DEFAULT_USER_AGENT = (
    "TitanBankingResearchAgent/1.0 "
    "(https://github.com/tobypong/titan_oa; research-assessment)"
)
ACTION_API_URL = "https://en.wikipedia.org/w/api.php"
REST_SUMMARY_BASE = "https://en.wikipedia.org/api/rest_v1/page/summary"

_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html(text: str) -> str:
    return html.unescape(_HTML_TAG_RE.sub("", text or "")).strip()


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


class WikipediaTool(BaseTool):
    """Search Wikipedia articles and retrieve plain-text extracts and summaries."""

    name = "wikipedia"
    description = (
        "Search Wikipedia for banking, financial regulation, macroeconomics, and "
        "general conceptual background using MediaWiki Action API and REST summaries."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search terms for Wikipedia"},
            "max_results": {
                "type": "integer",
                "default": 3,
                "minimum": 1,
                "maximum": 5,
                "description": "Maximum number of Wikipedia articles to return (1-5)",
            },
        },
        "required": ["query"],
    }

    def __init__(
        self,
        client: httpx.Client | None = None,
        timeout_s: float = 20.0,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self.client = client
        self.timeout_s = timeout_s
        self.user_agent = user_agent

    def _clamp_max_results(self, raw_val: Any) -> int:
        try:
            val = int(raw_val)
        except (TypeError, ValueError):
            val = 3
        return max(1, min(5, val))

    def canonical_key(self, args: dict[str, Any]) -> str:
        safe_args = args if isinstance(args, dict) else {}
        norm_query = " ".join(str(safe_args.get("query") or "").strip().lower().split())
        max_results = self._clamp_max_results(safe_args.get("max_results", 3))
        return f"query={norm_query}|max={max_results}"

    def _request_json(
        self,
        client: httpx.Client,
        url: str,
        params: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str | None, str | None, dict[str, Any] | None]:
        headers = {"User-Agent": self.user_agent, "Accept": "application/json"}
        try:
            resp = client.get(url, params=params, headers=headers, timeout=self.timeout_s)
        except httpx.TimeoutException as exc:
            return None, "timeout", f"Wikipedia request timed out: {exc}", None
        except httpx.HTTPError as exc:
            return None, "network_error", f"Wikipedia network error: {exc}", None

        if resp.status_code != 200:
            err_type, err_payload = _http_status_error(resp.status_code, resp.headers)
            return None, err_type, f"Wikipedia HTTP {resp.status_code} from {url}", err_payload

        try:
            data = resp.json()
        except (json.JSONDecodeError, ValueError) as exc:
            return None, "parse_error", f"Failed to parse Wikipedia JSON response: {exc}", None

        if not isinstance(data, dict):
            return None, "parse_error", "Wikipedia JSON response was not an object", None
        return data, None, None, None

    def execute(self, args: dict[str, Any]) -> ToolResult:
        start = time.perf_counter()
        safe_args = args if isinstance(args, dict) else {}
        query = " ".join(str(safe_args.get("query") or "").strip().split())
        max_results = self._clamp_max_results(safe_args.get("max_results", 3))
        canonical = self.canonical_key(safe_args)

        if not query:
            return ToolResult(
                tool_name=self.name,
                canonical_key=canonical,
                success=False,
                summary="Wikipedia search failed: missing required 'query' parameter.",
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
            # Step 1: Action API search
            search_data, err_type, err_msg, err_payload = self._request_json(
                client,
                ACTION_API_URL,
                params={
                    "action": "query",
                    "list": "search",
                    "srsearch": query,
                    "srlimit": max_results,
                    "format": "json",
                },
            )
            if err_type is not None or search_data is None:
                return ToolResult(
                    tool_name=self.name,
                    canonical_key=canonical,
                    success=False,
                    summary=f"Wikipedia search failed for '{query}': {err_msg}",
                    error=err_msg,
                    error_type=err_type,
                    raw_payload=err_payload,
                    latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
                )

            search_hits = search_data.get("query", {}).get("search", [])
            if not isinstance(search_hits, list) or not search_hits:
                return ToolResult(
                    tool_name=self.name,
                    canonical_key=canonical,
                    success=False,
                    summary=f"No Wikipedia articles found for '{query}'.",
                    error=f"No Wikipedia search results for '{query}'",
                    error_type="not_found",
                    raw_payload={"search_count": 0},
                    latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
                )

            ordered_hits = [h for h in search_hits[:max_results] if isinstance(h, dict) and h.get("title")]
            titles = [str(h["title"]) for h in ordered_hits]
            if not titles:
                return ToolResult(
                    tool_name=self.name,
                    canonical_key=canonical,
                    success=False,
                    summary=f"No Wikipedia articles found for '{query}'.",
                    error=f"No valid Wikipedia titles in search results for '{query}'",
                    error_type="not_found",
                    latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
                )

            # Step 2: Action API plain-text extracts + full URLs
            extract_data, err_type, err_msg, err_payload = self._request_json(
                client,
                ACTION_API_URL,
                params={
                    "action": "query",
                    "prop": "extracts|info",
                    "explaintext": 1,
                    "exsectionformat": "plain",
                    "exlimit": "max",
                    "inprop": "url",
                    "titles": "|".join(titles),
                    "format": "json",
                },
            )
            if err_type is not None or extract_data is None:
                return ToolResult(
                    tool_name=self.name,
                    canonical_key=canonical,
                    success=False,
                    summary=f"Wikipedia extract retrieval failed for '{query}': {err_msg}",
                    error=err_msg,
                    error_type=err_type,
                    raw_payload=err_payload,
                    latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
                )

            pages_raw = extract_data.get("query", {}).get("pages", {})
            pages_by_title: dict[str, dict[str, Any]] = {}
            pages_by_id: dict[str, dict[str, Any]] = {}
            if isinstance(pages_raw, dict):
                for pid, page_obj in pages_raw.items():
                    if isinstance(page_obj, dict):
                        pages_by_id[str(pid)] = page_obj
                        ptitle = str(page_obj.get("title") or "").strip().lower()
                        if ptitle:
                            pages_by_title[ptitle] = page_obj

            # Best-effort intro fetch when MediaWiki returns empty body extracts in multi-title query
            if len(titles) > 1:
                missing_extract_titles: list[str] = []
                has_secondary_missing = False
                for idx, hit in enumerate(ordered_hits):
                    hit_title = str(hit["title"])
                    hit_pageid = str(hit.get("pageid") or "")
                    page_obj = pages_by_id.get(hit_pageid) or pages_by_title.get(hit_title.strip().lower(), {})
                    if not str(page_obj.get("extract") or "").strip():
                        missing_extract_titles.append(hit_title)
                        if idx >= 1:
                            has_secondary_missing = True

                if has_secondary_missing and missing_extract_titles:
                    sec_data, _, _, _ = self._request_json(
                        client,
                        ACTION_API_URL,
                        params={
                            "action": "query",
                            "prop": "extracts",
                            "explaintext": 1,
                            "exintro": 1,
                            "exchars": 1200,
                            "exlimit": "max",
                            "exsectionformat": "plain",
                            "titles": "|".join(missing_extract_titles),
                            "format": "json",
                        },
                    )
                    if isinstance(sec_data, dict):
                        sec_pages = sec_data.get("query", {}).get("pages", {})
                        if isinstance(sec_pages, dict):
                            for pid, sec_obj in sec_pages.items():
                                if not isinstance(sec_obj, dict):
                                    continue
                                sec_extract = str(sec_obj.get("extract") or "").strip()
                                if not sec_extract:
                                    continue
                                pid_str = str(pid)
                                sec_title_key = str(sec_obj.get("title") or "").strip().lower()
                                if pid_str in pages_by_id:
                                    pages_by_id[pid_str]["extract"] = sec_extract
                                elif sec_title_key in pages_by_title:
                                    pages_by_title[sec_title_key]["extract"] = sec_extract
                                else:
                                    pages_by_id[pid_str] = sec_obj
                                    if sec_title_key:
                                        pages_by_title[sec_title_key] = sec_obj

            # Step 3: REST v1 summary enrichment for top hit (best-effort)
            top_title = titles[0]
            rest_url = f"{REST_SUMMARY_BASE}/{quote(top_title, safe='')}"
            rest_data, _, _, _ = self._request_json(client, rest_url)

            evidence: list[EvidenceItem] = []
            for idx, hit in enumerate(ordered_hits):
                hit_title = str(hit["title"])
                hit_pageid = str(hit.get("pageid") or "")
                page_obj = pages_by_id.get(hit_pageid) or pages_by_title.get(hit_title.strip().lower(), {})

                page_title = str(page_obj.get("title") or hit_title)
                page_id = str(page_obj.get("pageid") or hit_pageid)
                extract_text = str(page_obj.get("extract") or "").strip()
                search_snippet = _strip_html(str(hit.get("snippet") or ""))

                canonical_url = str(
                    page_obj.get("fullurl")
                    or page_obj.get("canonicalurl")
                    or f"https://en.wikipedia.org/wiki/{quote(page_title.replace(' ', '_'), safe=':/_()')}"
                )
                description: str | None = None
                published_date: str | None = None

                if idx == 0 and isinstance(rest_data, dict):
                    desktop_url = (
                        rest_data.get("content_urls", {})
                        .get("desktop", {})
                        .get("page")
                    )
                    if isinstance(desktop_url, str) and desktop_url.startswith("http"):
                        canonical_url = desktop_url
                    if isinstance(rest_data.get("description"), str):
                        description = rest_data["description"].strip() or None
                    rest_ts = rest_data.get("timestamp")
                    if isinstance(rest_ts, str) and len(rest_ts.strip()) >= 10:
                        published_date = rest_ts.strip()[:10]
                    if not extract_text and isinstance(rest_data.get("extract"), str):
                        extract_text = rest_data["extract"].strip()

                if published_date is None:
                    hit_ts = hit.get("timestamp")
                    touched_ts = page_obj.get("touched")
                    if isinstance(hit_ts, str) and len(hit_ts.strip()) >= 10:
                        published_date = hit_ts.strip()[:10]
                    elif isinstance(touched_ts, str) and len(touched_ts.strip()) >= 10:
                        published_date = touched_ts.strip()[:10]

                snippet = extract_text or search_snippet
                if len(snippet) > 3500:
                    snippet = snippet[:3497].rstrip() + "..."

                metadata: dict[str, Any] = {
                    "pageid": page_id,
                    "search_snippet": search_snippet,
                }
                if description:
                    metadata["description"] = description

                evidence.append(
                    EvidenceItem(
                        id="",
                        source_type="wikipedia",
                        title=page_title,
                        url=canonical_url,
                        snippet=snippet,
                        identifier=page_id,
                        published_date=published_date,
                        metadata=metadata,
                    )
                )

            if not evidence:
                return ToolResult(
                    tool_name=self.name,
                    canonical_key=canonical,
                    success=False,
                    summary=f"No usable Wikipedia extracts retrieved for '{query}'.",
                    error=f"No usable Wikipedia pages for '{query}'",
                    error_type="not_found",
                    latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
                )

            top_titles = ", ".join(item.title for item in evidence)
            return ToolResult(
                tool_name=self.name,
                canonical_key=canonical,
                success=True,
                summary=f"Retrieved {len(evidence)} Wikipedia article(s) for '{query}': {top_titles}.",
                evidence=evidence,
                raw_payload={
                    "query": query,
                    "titles": [item.title for item in evidence],
                    "rest_enriched": isinstance(rest_data, dict),
                },
                latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
            )
        finally:
            if owns_client:
                client.close()

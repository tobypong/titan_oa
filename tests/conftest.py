"""Shared pytest fixtures, MockTransport builders, fake LLM helpers, and trace helpers."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest

from research_agent.config import Config
from research_agent.tools.registry import ToolRegistry


class FakeClock:
    """Deterministic monotonic clock for rate-limit and circuit-breaker tests."""

    def __init__(self, initial: float = 100.0) -> None:
        self.now = float(initial)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


@dataclass
class _FallbackLLMResponse:
    text: str
    parsed_json: dict[str, Any] | list[Any] | None = None
    input_tokens: int = 10
    output_tokens: int = 10
    model: str = "fake-model"
    provider: str = "fake"
    latency_ms: float = 1.0


class FakeLLMProvider:
    """Scripted offline LLM provider compatible with ResearchAgent for M2 tests."""

    def __init__(
        self,
        json_responses: list[dict[str, Any] | list[Any] | Exception] | None = None,
        text_responses: list[str | Exception] | None = None,
        provider_name: str = "fake",
        model_name: str = "fake-model",
    ) -> None:
        self.provider_name = provider_name
        self.model_name = model_name
        self._json_queue = list(json_responses or [])
        self._text_queue = list(text_responses or [])
        self.json_calls: list[dict[str, Any]] = []
        self.text_calls: list[dict[str, Any]] = []

    def _make_response(
        self,
        *,
        text: str,
        parsed_json: dict[str, Any] | list[Any] | None = None,
    ) -> Any:
        try:
            from research_agent.llm.base import LLMResponse

            return LLMResponse(
                text=text,
                parsed_json=parsed_json,
                input_tokens=10,
                output_tokens=10,
                model=self.model_name,
                provider=self.provider_name,
                latency_ms=1.0,
            )
        except ImportError:
            return _FallbackLLMResponse(
                text=text,
                parsed_json=parsed_json,
                model=self.model_name,
                provider=self.provider_name,
            )

    def generate_json(
        self,
        system_prompt: str,
        user_prompt: str,
        schema_hint: str | None = None,
        temperature: float = 0.0,
    ) -> Any:
        self.json_calls.append(
            {
                "system_prompt": system_prompt,
                "user_prompt": user_prompt,
                "schema_hint": schema_hint,
                "temperature": temperature,
            }
        )
        if not self._json_queue:
            raise AssertionError("FakeLLMProvider.generate_json called with empty queue")
        item = self._json_queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return self._make_response(text=json.dumps(item), parsed_json=item)

    def generate_text(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.1,
    ) -> Any:
        self.text_calls.append(
            {
                "system_prompt": system_prompt,
                "user_prompt": user_prompt,
                "temperature": temperature,
            }
        )
        if not self._text_queue:
            raise AssertionError("FakeLLMProvider.generate_text called with empty queue")
        item = self._text_queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return self._make_response(text=item, parsed_json=None)


def make_wikipedia_transport(
    *,
    search_hits: list[dict[str, Any]] | None = None,
    pages_by_id: dict[str, dict[str, Any]] | None = None,
    secondary_pages_by_id: dict[str, dict[str, Any]] | None = None,
    rest_summary: dict[str, Any] | None = None,
    rest_status: int = 200,
    search_status: int = 200,
    extract_status: int = 200,
    secondary_status: int = 200,
    on_request: Callable[[httpx.Request], None] | None = None,
) -> httpx.MockTransport:
    """Build an httpx.MockTransport for Wikipedia Action API + REST v1 summary."""

    default_hits = [
        {
            "pageid": 123456,
            "title": "Basel III",
            "snippet": "<span>Basel III</span> is an international regulatory accord.",
        },
        {
            "pageid": 654321,
            "title": "Capital requirement",
            "snippet": "Regulatory capital adequacy framework.",
        },
    ]
    default_pages = {
        "123456": {
            "pageid": 123456,
            "title": "Basel III",
            "fullurl": "https://en.wikipedia.org/wiki/Basel_III",
            "extract": "Basel III is a global, voluntary regulatory framework on bank capital adequacy.",
        },
        "654321": {
            "pageid": 654321,
            "title": "Capital requirement",
            "fullurl": "https://en.wikipedia.org/wiki/Capital_requirement",
            "extract": "A capital requirement is the amount of capital a bank must hold.",
        },
    }
    default_rest = {
        "title": "Basel III",
        "description": "International regulatory framework for banks",
        "timestamp": "2025-11-12T10:15:00Z",
        "content_urls": {"desktop": {"page": "https://en.wikipedia.org/wiki/Basel_III"}},
        "extract": "Basel III REST extract.",
    }

    hits = default_hits if search_hits is None else search_hits
    pages = default_pages if pages_by_id is None else pages_by_id
    rest = default_rest if rest_summary is None else rest_summary

    def handler(request: httpx.Request) -> httpx.Response:
        if on_request is not None:
            on_request(request)

        url_str = str(request.url)
        if "/api/rest_v1/page/summary/" in url_str:
            if rest_status != 200:
                return httpx.Response(rest_status, json={"title": "Not found"})
            return httpx.Response(200, json=rest)

        if "/w/api.php" in url_str:
            params = request.url.params
            if params.get("list") == "search":
                if search_status != 200:
                    return httpx.Response(search_status, json={"error": "search failed"})
                return httpx.Response(200, json={"query": {"search": hits}})
            if params.get("prop") == "extracts|info":
                if extract_status != 200:
                    return httpx.Response(extract_status, json={"error": "extract failed"})
                return httpx.Response(200, json={"query": {"pages": pages}})
            if params.get("prop") == "extracts":
                if secondary_status != 200:
                    return httpx.Response(secondary_status, json={"error": "secondary extract failed"})
                return httpx.Response(200, json={"query": {"pages": secondary_pages_by_id or {}}})

        return httpx.Response(404, json={"error": "unexpected wikipedia url"})

    return httpx.MockTransport(handler)


def make_arxiv_atom_xml(entries: list[dict[str, Any]]) -> str:
    """Render deterministic Atom XML payload matching export.arxiv.org responses."""
    entry_blocks: list[str] = []
    for entry in entries:
        arxiv_id = entry.get("id", "http://arxiv.org/abs/2401.01234v2")
        title = entry.get("title", "Credit Risk Modeling with Machine Learning")
        summary = entry.get("summary", "We evaluate gradient boosted trees and neural nets on credit risk.")
        published = entry.get("published", "2024-01-03T12:00:00Z")
        authors_xml = "".join(
            f"<author><name>{name}</name></author>"
            for name in entry.get("authors", ["Alice Smith", "Bob Jones"])
        )
        cats_xml = "".join(
            f'<category term="{cat}" scheme="http://arxiv.org/schemas/atom"/>'
            for cat in entry.get("categories", ["q-fin.RM", "cs.LG"])
        )
        entry_blocks.append(
            f"<entry>"
            f"<id>{arxiv_id}</id>"
            f"<published>{published}</published>"
            f"<title>{title}</title>"
            f"<summary>{summary}</summary>"
            f"{authors_xml}"
            f"{cats_xml}"
            f"</entry>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom" '
        'xmlns:arxiv="http://arxiv.org/schemas/atom">'
        "<title>ArXiv Query</title>"
        + "".join(entry_blocks)
        + "</feed>"
    )


def make_arxiv_transport(
    *,
    entries: list[dict[str, Any]] | None = None,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
    raw_text: str | None = None,
    on_request: Callable[[httpx.Request], None] | None = None,
) -> httpx.MockTransport:
    """Build an httpx.MockTransport for arXiv Atom API."""
    default_entries = [
        {
            "id": "http://arxiv.org/abs/2401.01234v2",
            "title": "Deep Learning for Credit Risk Assessment",
            "summary": "Empirical evaluation of default probability models in retail banking.",
            "published": "2024-01-15T00:00:00Z",
            "authors": ["Jane Doe", "John Roe"],
            "categories": ["q-fin.RM", "stat.ML"],
        }
    ]
    xml_body = (
        raw_text
        if raw_text is not None
        else make_arxiv_atom_xml(default_entries if entries is None else entries)
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if on_request is not None:
            on_request(request)
        if status_code != 200:
            return httpx.Response(status_code, headers=headers or {}, text=raw_text or "error")
        return httpx.Response(200, headers={"Content-Type": "application/atom+xml"}, text=xml_body)

    return httpx.MockTransport(handler)


def make_openalex_transport(
    *,
    openalex_results: list[dict[str, Any]] | None = None,
    openalex_status: int = 200,
    openalex_headers: dict[str, str] | None = None,
    openalex_raw_text: str | None = None,
    crossref_items: list[dict[str, Any]] | None = None,
    crossref_status: int = 200,
    crossref_headers: dict[str, str] | None = None,
    crossref_raw_text: str | None = None,
    on_request: Callable[[httpx.Request], None] | None = None,
) -> httpx.MockTransport:
    """Build an httpx.MockTransport covering api.openalex.org and api.crossref.org."""
    default_oa_results = [
        {
            "id": "https://openalex.org/W2741809807",
            "display_name": "Deep Credit Risk Modeling with Transformers",
            "publication_date": "2024-03-10",
            "doi": "https://doi.org/10.1016/j.jbankfin.2024.107001",
            "cited_by_count": 42,
            "ids": {
                "openalex": "https://openalex.org/W2741809807",
                "doi": "https://doi.org/10.1016/j.jbankfin.2024.107001",
                "arxiv": "https://arxiv.org/abs/2403.05555",
            },
            "primary_location": {
                "landing_page_url": "https://www.sciencedirect.com/science/article/pii/S037842662400001",
                "source": {"display_name": "Journal of Banking & Finance"},
            },
            "open_access": {"oa_url": "https://arxiv.org/pdf/2403.05555"},
            "authorships": [
                {"author": {"display_name": "Alice Quant"}},
                {"author": {"display_name": "Bob Banker"}},
            ],
            "abstract_inverted_index": {
                "We": [0],
                "evaluate": [1],
                "transformer": [2],
                "models": [3],
                "for": [4],
                "banking": [5],
                "credit": [6],
                "risk": [7],
                "scoring.": [8],
            },
            "topics": [{"display_name": "Credit Risk"}],
        }
    ]
    default_cr_items = [
        {
            "title": ["Crossref Fallback Paper on Credit Risk"],
            "DOI": "10.1007/s10693-024-00421-x",
            "URL": "https://dx.doi.org/10.1007/s10693-024-00421-x",
            "author": [{"given": "Carol", "family": "Researcher"}],
            "published-print": {"date-parts": [[2024, 6, 15]]},
            "container-title": ["Journal of Financial Services Research"],
            "is-referenced-by-count": 11,
            "abstract": "<jats:p>Empirical study of <b>credit risk</b> models.</jats:p>",
        }
    ]

    oa_payload = default_oa_results if openalex_results is None else openalex_results
    cr_payload = default_cr_items if crossref_items is None else crossref_items

    def handler(request: httpx.Request) -> httpx.Response:
        if on_request is not None:
            on_request(request)

        url_str = str(request.url)
        if "api.openalex.org" in url_str:
            if openalex_status != 200:
                return httpx.Response(
                    openalex_status,
                    headers=openalex_headers or {},
                    text=openalex_raw_text or "OpenAlex error",
                )
            if openalex_raw_text is not None:
                return httpx.Response(200, text=openalex_raw_text)
            return httpx.Response(200, json={"results": oa_payload})

        if "api.crossref.org" in url_str:
            if crossref_status != 200:
                return httpx.Response(
                    crossref_status,
                    headers=crossref_headers or {},
                    text=crossref_raw_text or "Crossref error",
                )
            if crossref_raw_text is not None:
                return httpx.Response(200, text=crossref_raw_text)
            return httpx.Response(200, json={"message": {"items": cr_payload}})

        return httpx.Response(404, json={"error": "unexpected academic url"})

    return httpx.MockTransport(handler)


def make_fred_transport(
    *,
    csv_rows: list[tuple[str, str]] | None = None,
    csv_status: int = 200,
    csv_raw_text: str | None = None,
    api_observations: list[dict[str, str]] | None = None,
    api_obs_status: int = 200,
    api_series_meta: dict[str, Any] | None = None,
    api_search_results: list[dict[str, Any]] | None = None,
    api_search_status: int = 200,
    on_request: Callable[[httpx.Request], None] | None = None,
) -> httpx.MockTransport:
    """Build an httpx.MockTransport covering FRED CSV, observations API, series API, and search API."""

    def handler(request: httpx.Request) -> httpx.Response:
        if on_request is not None:
            on_request(request)

        url_str = str(request.url)
        if "fredgraph.csv" in url_str:
            if csv_status != 200:
                return httpx.Response(csv_status, text="CSV error")
            if csv_raw_text is not None:
                return httpx.Response(200, text=csv_raw_text)
            rows = csv_rows or [("2024-01-01", "3.7"), ("2025-01-01", "4.1")]
            lines = ["observation_date,VALUE"] + [f"{d},{v}" for d, v in rows]
            return httpx.Response(200, text="\n".join(lines))

        if "/fred/series/search" in url_str:
            if api_search_status != 200:
                return httpx.Response(api_search_status, json={"error_message": f"HTTP {api_search_status}"})
            return httpx.Response(200, json={"seriess": api_search_results or []})

        if "/fred/series/observations" in url_str:
            if api_obs_status != 200:
                return httpx.Response(api_obs_status, json={"error_message": f"HTTP {api_obs_status}"})
            return httpx.Response(200, json={"observations": api_observations or []})

        if "/fred/series" in url_str:
            meta = api_series_meta or {
                "id": request.url.params.get("series_id", "UNRATE"),
                "title": "Unemployment Rate",
                "units": "Percent",
                "frequency": "Monthly",
            }
            return httpx.Response(200, json={"seriess": [meta]})

        return httpx.Response(404, json={"error": "unexpected fred url"})

    return httpx.MockTransport(handler)


@pytest.fixture
def fake_clock() -> FakeClock:
    return FakeClock(initial=1000.0)


@pytest.fixture
def tmp_traces_dir(tmp_path: Path) -> Path:
    traces_dir = tmp_path / "traces"
    traces_dir.mkdir(parents=True, exist_ok=True)
    return traces_dir


@pytest.fixture
def offline_config(tmp_traces_dir: Path) -> Config:
    return Config(
        llm_provider="ollama",
        traces_dir=str(tmp_traces_dir),
        http_timeout_s=5.0,
        max_steps=4,
    )


@pytest.fixture
def empty_registry() -> ToolRegistry:
    return ToolRegistry()

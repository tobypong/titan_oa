"""100% offline tests for WikipediaTool, ArxivTool, FredTool, and secret sanitization."""

from __future__ import annotations

import httpx
import pytest

from research_agent.config import Config
from research_agent.tools.arxiv import ArxivTool
from research_agent.tools.fred import FredTool, compute_fred_statistics
from research_agent.tools.openalex import OpenAlexTool, reconstruct_abstract
from research_agent.tools.reliability import FaultInjector
from research_agent.tools.wikipedia import WikipediaTool
from tests.conftest import (
    FakeClock,
    make_arxiv_transport,
    make_fred_transport,
    make_openalex_transport,
    make_wikipedia_transport,
)


# ---------------------------------------------------------------------------
# WikipediaTool
# ---------------------------------------------------------------------------


def test_wikipedia_three_step_enrichment_success() -> None:
    seen_urls: list[str] = []
    transport = make_wikipedia_transport(on_request=lambda req: seen_urls.append(str(req.url)))
    with httpx.Client(transport=transport) as client:
        tool = WikipediaTool(client=client)
        result = tool.execute({"query": "Basel III", "max_results": 2})

    assert result.success is True
    assert result.tool_name == "wikipedia"
    assert len(result.evidence) == 2
    assert len(seen_urls) == 3
    assert "list=search" in seen_urls[0]
    assert "prop=extracts%7Cinfo" in seen_urls[1] or "prop=extracts|info" in seen_urls[1]
    assert "/api/rest_v1/page/summary/Basel%20III" in seen_urls[2]

    top = result.evidence[0]
    assert top.source_type == "wikipedia"
    assert top.title == "Basel III"
    assert top.identifier == "123456"
    assert top.url == "https://en.wikipedia.org/wiki/Basel_III"
    assert top.published_date == "2025-11-12"
    assert top.metadata["description"] == "International regulatory framework for banks"
    assert "regulatory framework" in top.snippet
    assert result.raw_payload["rest_enriched"] is True


def test_wikipedia_tolerates_non_200_rest_summary() -> None:
    transport = make_wikipedia_transport(rest_status=404)
    with httpx.Client(transport=transport) as client:
        tool = WikipediaTool(client=client)
        result = tool.execute({"query": "Basel III", "max_results": 1})

    assert result.success is True
    assert len(result.evidence) == 1
    assert result.evidence[0].url == "https://en.wikipedia.org/wiki/Basel_III"
    assert "regulatory framework" in result.evidence[0].snippet
    assert result.raw_payload["rest_enriched"] is False


def test_wikipedia_empty_search_returns_not_found() -> None:
    transport = make_wikipedia_transport(search_hits=[])
    with httpx.Client(transport=transport) as client:
        tool = WikipediaTool(client=client)
        result = tool.execute({"query": "xyznonexistentterm"})

    assert result.success is False
    assert result.error_type == "not_found"
    assert result.evidence == []


@pytest.mark.parametrize(
    "bad_args,expected",
    [
        ({}, "query=|max=3"),
        ({"query": None, "max_results": "bad"}, "query=|max=3"),
        ({"query": "  Basel   III  ", "max_results": 99}, "query=basel iii|max=5"),
        ({"query": "Capital", "max_results": 0}, "query=capital|max=1"),
        (None, "query=|max=3"),
    ],
)
def test_wikipedia_canonical_key_safe_on_malformed_args(bad_args: object, expected: str) -> None:
    tool = WikipediaTool()
    assert tool.canonical_key(bad_args) == expected  # type: ignore[arg-type]


def test_wikipedia_http_503_maps_to_http_5xx() -> None:
    transport = make_wikipedia_transport(search_status=503)
    with httpx.Client(transport=transport) as client:
        tool = WikipediaTool(client=client)
        result = tool.execute({"query": "Basel III"})

    assert result.success is False
    assert result.error_type == "http_5xx"


def test_wikipedia_primary_omits_exintro_exchars_and_slices_at_3500() -> None:
    extract_params: list[dict[str, str]] = []
    long_body = ("Basel III capital adequacy rules. " * 200).strip()  # > 3500 chars

    def on_req(req: httpx.Request) -> None:
        if req.url.params.get("prop") == "extracts|info":
            extract_params.append(dict(req.url.params))

    transport = make_wikipedia_transport(
        search_hits=[{"pageid": 123456, "title": "Basel III", "snippet": "Basel III"}],
        pages_by_id={
            "123456": {
                "pageid": 123456,
                "title": "Basel III",
                "fullurl": "https://en.wikipedia.org/wiki/Basel_III",
                "extract": long_body,
            }
        },
        on_request=on_req,
    )
    with httpx.Client(transport=transport) as client:
        tool = WikipediaTool(client=client)
        result = tool.execute({"query": "Basel III", "max_results": 1})

    assert result.success is True
    assert len(extract_params) == 1
    assert "exintro" not in extract_params[0]
    assert "exchars" not in extract_params[0]
    snippet = result.evidence[0].snippet
    assert len(snippet) == 3500
    assert snippet.endswith("...")


def test_wikipedia_secondary_extract_fallback_merges_and_ignores_errors() -> None:
    seen_props: list[str] = []

    def on_req(req: httpx.Request) -> None:
        prop = req.url.params.get("prop")
        if prop:
            seen_props.append(prop)

    # Secondary hit has empty extract -> triggers prop=extracts&exintro=1&exchars=1200
    transport = make_wikipedia_transport(
        pages_by_id={
            "123456": {
                "pageid": 123456,
                "title": "Basel III",
                "fullurl": "https://en.wikipedia.org/wiki/Basel_III",
                "extract": "Primary full body extract for Basel III.",
            },
            "654321": {
                "pageid": 654321,
                "title": "Capital requirement",
                "fullurl": "https://en.wikipedia.org/wiki/Capital_requirement",
                "extract": "",
            },
        },
        secondary_pages_by_id={
            "654321": {
                "pageid": 654321,
                "title": "Capital requirement",
                "extract": "Secondary intro extract merged cleanly.",
            }
        },
        on_request=on_req,
    )
    with httpx.Client(transport=transport) as client:
        tool = WikipediaTool(client=client)
        result = tool.execute({"query": "Basel III", "max_results": 2})

    assert result.success is True
    assert "extracts" in seen_props
    assert result.evidence[1].snippet == "Secondary intro extract merged cleanly."

    # Secondary error is ignored best-effort
    err_transport = make_wikipedia_transport(
        pages_by_id={
            "123456": {
                "pageid": 123456,
                "title": "Basel III",
                "fullurl": "https://en.wikipedia.org/wiki/Basel_III",
                "extract": "Primary full body extract for Basel III.",
            },
            "654321": {
                "pageid": 654321,
                "title": "Capital requirement",
                "fullurl": "https://en.wikipedia.org/wiki/Capital_requirement",
                "extract": "",
            },
        },
        secondary_status=503,
    )
    with httpx.Client(transport=err_transport) as client:
        tool = WikipediaTool(client=client)
        err_result = tool.execute({"query": "Basel III", "max_results": 2})

    assert err_result.success is True
    assert err_result.evidence[0].snippet == "Primary full body extract for Basel III."
    assert err_result.evidence[1].snippet == "Regulatory capital adequacy framework."


def test_wikipedia_secondary_hits_populate_published_date_from_timestamp_or_touched() -> None:
    transport = make_wikipedia_transport(
        search_hits=[
            {"pageid": 101, "title": "Basel III", "snippet": "Lead hit"},
            {
                "pageid": 102,
                "title": "Capital requirement",
                "snippet": "Second hit with search timestamp",
                "timestamp": "2026-01-15T08:30:00Z",
            },
            {
                "pageid": 103,
                "title": "Tier 1 capital",
                "snippet": "Third hit with page touched only",
            },
        ],
        pages_by_id={
            "101": {
                "pageid": 101,
                "title": "Basel III",
                "fullurl": "https://en.wikipedia.org/wiki/Basel_III",
                "extract": "Basel III body.",
            },
            "102": {
                "pageid": 102,
                "title": "Capital requirement",
                "fullurl": "https://en.wikipedia.org/wiki/Capital_requirement",
                "extract": "Capital requirement body.",
                "touched": "2026-02-01T00:00:00Z",
            },
            "103": {
                "pageid": 103,
                "title": "Tier 1 capital",
                "fullurl": "https://en.wikipedia.org/wiki/Tier_1_capital",
                "extract": "Tier 1 capital body.",
                "touched": "2025-09-20T14:22:10Z",
            },
        },
    )
    with httpx.Client(transport=transport) as client:
        tool = WikipediaTool(client=client)
        result = tool.execute({"query": "Basel III", "max_results": 3})

    assert result.success is True
    assert len(result.evidence) == 3
    assert result.evidence[0].published_date == "2025-11-12"
    assert result.evidence[1].published_date == "2026-01-15"
    assert result.evidence[2].published_date == "2025-09-20"


# ---------------------------------------------------------------------------
# ArxivTool
# ---------------------------------------------------------------------------


def test_arxiv_atom_parsing_base_id_and_canonical_url() -> None:
    seen_params: list[dict[str, str]] = []
    transport = make_arxiv_transport(
        entries=[
            {
                "id": "http://arxiv.org/abs/2305.09876v3",
                "title": "  Transformer Models   for Credit Scoring ",
                "summary": "  We benchmark transformers on banking default datasets. ",
                "published": "2023-05-16T18:30:00Z",
                "authors": ["Alice A.", "Bob B.", "Carol C.", "Dave D.", "Eve E."],
                "categories": ["q-fin.RM", "cs.LG"],
            }
        ],
        on_request=lambda req: seen_params.append(dict(req.url.params)),
    )
    with httpx.Client(transport=transport) as client:
        tool = ArxivTool(client=client, min_interval_s=0.0)
        result = tool.execute({"query": "credit risk machine learning", "max_results": 3})

    assert result.success is True
    assert len(result.evidence) == 1
    item = result.evidence[0]
    assert item.source_type == "arxiv"
    assert item.identifier == "2305.09876"
    assert item.url == "https://arxiv.org/abs/2305.09876"
    assert item.published_date == "2023-05-16"
    assert item.title == "Transformer Models for Credit Scoring"
    assert item.metadata["arxiv_id"] == "2305.09876"
    assert item.metadata["versioned_id"] == "2305.09876v3"
    assert "et al." in item.snippet
    assert "all:credit AND all:risk AND all:machine AND all:learning" == seen_params[0]["search_query"]


def test_arxiv_rate_limit_sleep_spacing(fake_clock: FakeClock) -> None:
    sleeps: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        fake_clock.advance(seconds)

    transport = make_arxiv_transport()
    with httpx.Client(transport=transport) as client:
        tool = ArxivTool(
            client=client,
            min_interval_s=3.0,
            sleep_fn=fake_sleep,
            clock_fn=fake_clock,
        )
        r1 = tool.execute({"query": "credit risk"})
        fake_clock.advance(1.2)
        r2 = tool.execute({"query": "stress testing"})

    assert r1.success is True
    assert r2.success is True
    assert sleeps == [pytest.approx(1.8)]


def test_arxiv_empty_feed_returns_not_found() -> None:
    transport = make_arxiv_transport(entries=[])
    with httpx.Client(transport=transport) as client:
        tool = ArxivTool(client=client, min_interval_s=0.0)
        result = tool.execute({"query": "nonexistent banking topic"})

    assert result.success is False
    assert result.error_type == "not_found"
    assert result.evidence == []


@pytest.mark.parametrize(
    "status_code,headers,raw_text,expected_error_type",
    [
        (429, {"Retry-After": "12"}, None, "http_429"),
        (503, None, None, "http_5xx"),
        (400, None, None, "http_4xx"),
        (200, None, "<feed><broken>", "parse_error"),
    ],
)
def test_arxiv_error_handling(
    status_code: int,
    headers: dict[str, str] | None,
    raw_text: str | None,
    expected_error_type: str,
) -> None:
    transport = make_arxiv_transport(status_code=status_code, headers=headers, raw_text=raw_text)
    with httpx.Client(transport=transport) as client:
        tool = ArxivTool(client=client, min_interval_s=0.0)
        result = tool.execute({"query": "credit risk"})

    assert result.success is False
    assert result.error_type == expected_error_type
    if status_code == 429:
        assert result.raw_payload["retry_after_s"] == 12.0


def test_arxiv_canonical_key_safe_on_malformed_args() -> None:
    tool = ArxivTool()
    assert tool.timeout_s == 10.0
    assert tool.canonical_key(None) == "query=|max=5|sort=relevance"  # type: ignore[arg-type]
    assert (
        tool.canonical_key({"query": "  Basel ", "max_results": 99, "sort_by": "invalid"})
        == "query=basel|max=10|sort=relevance"
    )


# ---------------------------------------------------------------------------
# OpenAlexTool
# ---------------------------------------------------------------------------


def test_openalex_reconstruct_abstract_valid_truncation_and_malformed() -> None:
    assert reconstruct_abstract({"credit": [0, 3], "risk": [1], "models": [2]}) == "credit risk models credit"
    assert reconstruct_abstract(None) == ""
    assert reconstruct_abstract([]) == ""
    assert reconstruct_abstract({"": [0], "   ": [1], "bad_pos": [True, False, -1, "2", None]}) == ""

    # Mixed valid + malformed entries (bool, negative, non-int, empty word)
    mixed = {
        "valid": [2],
        "start": [0, True, False, -5, "1"],
        "": [1],
        123: [1],  # type: ignore[dict-item]
    }
    assert reconstruct_abstract(mixed) == "start valid"

    # Truncation at <= 1200 chars
    long_index = {f"word{i:04d}": [i] for i in range(300)}
    reconstructed = reconstruct_abstract(long_index)
    assert len(reconstructed) <= 1200
    assert reconstructed.endswith("...")


def test_openalex_canonical_key_safe_on_malformed_args() -> None:
    tool = OpenAlexTool()
    assert tool.canonical_key(None) == "query=|max=5|sort=relevance"  # type: ignore[arg-type]
    assert tool.canonical_key({}) == "query=|max=5|sort=relevance"
    assert (
        tool.canonical_key({"query": "  Credit   Risk ", "max_results": 99, "sort_by": "submittedDate"})
        == "query=credit risk|max=10|sort=publication_date"
    )
    assert (
        tool.canonical_key({"query": "Basel", "max_results": "bad", "sort_by": "cited_by_count"})
        == "query=basel|max=5|sort=cited_by_count"
    )
    assert (
        tool.canonical_key({"query": "Basel", "max_results": 0, "sort_by": "unknown"})
        == "query=basel|max=1|sort=relevance"
    )


def test_openalex_primary_parsing_success() -> None:
    seen_reqs: list[tuple[str, dict[str, str]]] = []
    transport = make_openalex_transport(
        on_request=lambda req: seen_reqs.append((str(req.url), dict(req.url.params)))
    )
    with httpx.Client(transport=transport) as client:
        tool = OpenAlexTool(client=client)
        result = tool.execute(
            {"query": "credit risk transformers", "max_results": 3, "sort_by": "cited_by_count"}
        )

    assert result.success is True
    assert result.tool_name == "openalex"
    assert len(seen_reqs) == 1
    assert "api.openalex.org/works" in seen_reqs[0][0]
    assert seen_reqs[0][1]["sort"] == "cited_by_count:desc"
    assert seen_reqs[0][1]["per-page"] == "3"

    item = result.evidence[0]
    assert item.source_type == "openalex"
    assert item.url == "https://doi.org/10.1016/j.jbankfin.2024.107001"
    assert item.identifier == "10.1016/j.jbankfin.2024.107001"
    assert item.published_date == "2024-03-10"
    assert item.metadata["authors"] == ["Alice Quant", "Bob Banker"]
    assert item.metadata["cited_by_count"] == 42
    assert item.metadata["arxiv_id"] == "2403.05555"
    assert item.metadata["abstract"] == "We evaluate transformer models for banking credit risk scoring."
    assert result.raw_payload["fallback_chain"] == ["openalex"]


@pytest.mark.parametrize(
    "oa_status,oa_results",
    [
        (429, None),
        (503, None),
        (200, []),
    ],
)
def test_openalex_internal_crossref_fallback_on_error_or_empty(
    oa_status: int,
    oa_results: list[dict[str, object]] | None,
) -> None:
    seen_urls: list[str] = []
    transport = make_openalex_transport(
        openalex_status=oa_status,
        openalex_results=oa_results,
        on_request=lambda req: seen_urls.append(str(req.url)),
    )
    with httpx.Client(transport=transport) as client:
        tool = OpenAlexTool(client=client)
        result = tool.execute({"query": "credit risk", "max_results": 2})

    assert result.success is True
    assert result.tool_name == "openalex"
    assert any("api.openalex.org/works" in u for u in seen_urls)
    assert any("api.crossref.org/works" in u for u in seen_urls)
    assert result.raw_payload["fallback_chain"] == ["openalex", "crossref"]

    item = result.evidence[0]
    assert item.source_type == "crossref"
    assert item.identifier == "10.1007/s10693-024-00421-x"
    assert item.url == "https://doi.org/10.1007/s10693-024-00421-x"
    assert item.published_date == "2024-06-15"
    assert item.metadata["fallback_chain"] == ["openalex", "crossref"]
    assert "Empirical study of credit risk models." in item.metadata["abstract"]


def test_openalex_fault_injector_triggers_crossref_fallback_and_both_fail_preserves_retryable() -> None:
    injector = FaultInjector()
    injector.inject_fault("openalex_api", "http_429", count=1)

    seen_urls: list[str] = []
    transport = make_openalex_transport(on_request=lambda req: seen_urls.append(str(req.url)))
    with httpx.Client(transport=transport) as client:
        tool = OpenAlexTool(client=client, fault_injector=injector)
        result = tool.execute({"query": "post-quantum cryptography"})

    assert result.success is True
    assert result.tool_name == "openalex"
    assert result.evidence[0].source_type == "crossref"
    assert result.raw_payload["fallback_chain"] == ["openalex", "crossref"]
    assert result.raw_payload["openalex_error_type"] == "http_429"
    assert not any("api.openalex.org" in u for u in seen_urls)
    assert any("api.crossref.org" in u for u in seen_urls)

    # Both OpenAlex and Crossref failing preserves retryable error_type
    both_fail_transport = make_openalex_transport(openalex_status=429, crossref_status=503)
    with httpx.Client(transport=both_fail_transport) as client:
        tool = OpenAlexTool(client=client)
        fail_res = tool.execute({"query": "post-quantum cryptography"})

    assert fail_res.success is False
    assert fail_res.error_type == "http_5xx"
    assert fail_res.raw_payload["fallback_chain"] == ["openalex", "crossref"]


# ---------------------------------------------------------------------------
# FredTool
# ---------------------------------------------------------------------------


def _sample_unrate_csv_rows() -> list[tuple[str, str]]:
    return [
        ("2024-01-01", "3.7"),
        ("2024-04-01", "3.9"),
        ("2024-07-01", "."),  # missing observation must be skipped
        ("2024-10-01", "4.1"),
        ("2024-12-01", "4.1"),
        ("2025-01-01", "4.0"),
        ("2025-03-01", "4.2"),
        ("2025-04-01", "4.44"),
    ]


def test_fred_keyless_csv_parsing_and_exact_1y_math_with_short_lookback() -> None:
    transport = make_fred_transport(csv_rows=_sample_unrate_csv_rows())
    with httpx.Client(transport=transport) as client:
        tool = FredTool(client=client)
        result = tool.execute({"series_id": "UNRATE", "lookback_months": 3})

    assert result.success is True
    assert len(result.evidence) == 1
    item = result.evidence[0]
    assert item.source_type == "fred"
    assert item.identifier == "UNRATE"
    assert item.url == "https://fred.stlouisfed.org/series/UNRATE"
    assert item.published_date == "2025-04-01"

    # Even though lookback_months=3 (< 12), 1Y stats must still use full >=12M history:
    # latest: 2025-04-01 = 4.44; 1Y prior (2024-04-01) = 3.9; "." on 2024-07-01 skipped
    meta = item.metadata
    assert meta["latest_date"] == "2025-04-01"
    assert meta["latest_value"] == pytest.approx(4.44)
    assert meta["prior_1y_date"] == "2024-04-01"
    assert meta["prior_1y_value"] == pytest.approx(3.9)
    assert meta["yoy_abs_change"] == pytest.approx(0.54)
    assert meta["yoy_pct_change"] == pytest.approx(((4.44 - 3.9) / 3.9) * 100.0, rel=1e-4)
    assert meta["min_12m"] == pytest.approx(3.9)
    assert meta["max_12m"] == pytest.approx(4.44)
    assert meta["fallback_chain"] == ["fred_csv"]

    recent = result.raw_payload["recent_observations"]
    assert [pt["date"] for pt in recent] == ["2025-01-01", "2025-03-01", "2025-04-01"]
    assert result.raw_payload["observation_count_total"] == 7


def test_fred_nl_query_catalog_matching_and_canonical_key_sharing() -> None:
    transport = make_fred_transport(csv_rows=_sample_unrate_csv_rows())
    with httpx.Client(transport=transport) as client:
        tool = FredTool(client=client)
        assert tool.canonical_key({"query": "US unemployment rate"}) == tool.canonical_key(
            {"series_id": "UNRATE"}
        )
        result = tool.execute({"query": "US unemployment rate"})

    assert result.success is True
    assert result.evidence[0].identifier == "UNRATE"
    assert result.canonical_key == "series=UNRATE|lookback=24"


def test_fred_api_fallback_to_csv_under_fault_injector() -> None:
    injector = FaultInjector()
    injector.inject_fault("fred_api", "http_503", count=1)

    requested_urls: list[str] = []
    transport = make_fred_transport(
        csv_rows=_sample_unrate_csv_rows(),
        on_request=lambda req: requested_urls.append(str(req.url)),
    )
    with httpx.Client(transport=transport) as client:
        tool = FredTool(
            fred_api_key="super_secret_fred_key_999",
            fault_injector=injector,
            client=client,
        )
        result = tool.execute({"series_id": "UNRATE"})

    assert result.success is True
    assert result.raw_payload["fallback_chain"] == ["fred_api", "fred_csv"]
    assert result.evidence[0].metadata["fallback_chain"] == ["fred_api", "fred_csv"]
    assert "fred_api_error" in result.raw_payload
    assert "fred_api_error" in result.evidence[0].metadata
    assert any("fredgraph.csv" in u for u in requested_urls)
    assert not any("api.stlouisfed.org" in u for u in requested_urls)


def test_fred_series_search_with_key_vs_keyless_not_found() -> None:
    # Keyless unresolved query -> error_type="not_found"
    transport_keyless = make_fred_transport(csv_rows=_sample_unrate_csv_rows())
    with httpx.Client(transport=transport_keyless) as client:
        keyless_tool = FredTool(client=client)
        keyless_res = keyless_tool.execute({"query": "obscure regional widget index"})

    assert keyless_res.success is False
    assert keyless_res.error_type == "not_found"

    # With API key -> calls /fred/series/search then observations
    seen_urls: list[str] = []
    transport_with_key = make_fred_transport(
        api_search_results=[
            {
                "id": "CUSR0000SEHA",
                "title": "Rent of Primary Residence",
                "units": "Index",
                "frequency": "Monthly",
            }
        ],
        api_observations=[
            {"date": "2024-02-01", "value": "410.0"},
            {"date": "2024-08-01", "value": "."},
            {"date": "2025-02-01", "value": "426.4"},
        ],
        api_series_meta={
            "id": "CUSR0000SEHA",
            "title": "Rent of Primary Residence",
            "units": "Index",
            "frequency": "Monthly",
        },
        on_request=lambda req: seen_urls.append(str(req.url)),
    )
    with httpx.Client(transport=transport_with_key) as client:
        keyed_tool = FredTool(fred_api_key="test_fred_secret_abc", client=client)
        keyed_res = keyed_tool.execute({"query": "rent of primary residence"})

    assert keyed_res.success is True
    assert keyed_res.evidence[0].identifier == "CUSR0000SEHA"
    assert keyed_res.raw_payload["fallback_chain"] == ["fred_api"]
    assert any("/fred/series/search" in u for u in seen_urls)
    assert any("/fred/series/observations" in u for u in seen_urls)


def test_fred_redacts_api_key_everywhere_and_config_masks_keys() -> None:
    secret = "my_secret_fred_key_12345"

    def error_handler(request: httpx.Request) -> httpx.Response:
        # Simulate network/transport error containing the full URL with api_key=
        if "/fred/series/observations" in str(request.url):
            raise httpx.ConnectError(f"Connection failed for {request.url}", request=request)
        return httpx.Response(
            500,
            text=f"Upstream error at https://api.stlouisfed.org/fred/series?api_key={secret}",
        )

    transport = httpx.MockTransport(error_handler)
    with httpx.Client(transport=transport) as client:
        tool = FredTool(fred_api_key=secret, client=client)
        result = tool.execute({"series_id": "UNRATE"})

    assert result.success is False
    serialized = str(result.to_dict())
    assert secret not in serialized
    assert "api_key=***" in (result.raw_payload.get("fred_api_error") or "")

    cfg = Config(
        gemini_api_key="gem_secret_val",
        groq_api_key="groq_secret_val",
        fred_api_key=secret,
    )
    assert "gem_secret_val" not in repr(cfg)
    assert "groq_secret_val" not in repr(cfg)
    assert secret not in repr(cfg)
    summary = cfg.safe_summary()
    assert summary["has_gemini_key"] is True
    assert summary["has_groq_key"] is True
    assert summary["has_fred_key"] is True


def test_fred_lookback_up_to_300_and_canonical_key_backward_compat_vs_dates() -> None:
    tool = FredTool()
    assert tool.canonical_key({"series_id": "FEDFUNDS"}) == "series=FEDFUNDS|lookback=24"
    assert tool.canonical_key({"series_id": "FEDFUNDS", "lookback_months": 300}) == "series=FEDFUNDS|lookback=300"
    assert tool.canonical_key({"series_id": "FEDFUNDS", "lookback_months": 999}) == "series=FEDFUNDS|lookback=300"
    assert (
        tool.canonical_key(
            {
                "series_id": "FEDFUNDS",
                "lookback_months": 24,
                "start_date": " 2008-01-01 ",
                "end_date": "2009-12-31",
            }
        )
        == "series=FEDFUNDS|lookback=24|start=2008-01-01|end=2009-12-31"
    )
    # Malformed dates never raise in canonical_key
    assert (
        tool.canonical_key({"series_id": "FEDFUNDS", "start_date": "not-a-date"})
        == "series=FEDFUNDS|lookback=24|start=not-a-date|end="
    )


def test_fred_window_stats_milestones_and_lookback_300() -> None:
    historical_rows = [
        ("2008-01-01", "3.94"),
        ("2008-04-01", "2.28"),
        ("2008-07-01", "2.01"),
        ("2008-10-01", "0.97"),
        ("2008-12-01", "0.16"),
        ("2009-03-01", "0.18"),
        ("2009-06-01", "0.21"),
        ("2024-04-01", "5.33"),
        ("2025-04-01", "4.33"),
    ]
    transport = make_fred_transport(csv_rows=historical_rows)
    with httpx.Client(transport=transport) as client:
        tool = FredTool(client=client)
        # Date range window_stats + milestone sampling
        res_window = tool.execute(
            {
                "series_id": "FEDFUNDS",
                "start_date": "2008-01-01",
                "end_date": "2009-06-01",
            }
        )
        # lookback_months=300 triggers window_stats too
        res_300 = tool.execute({"series_id": "FEDFUNDS", "lookback_months": 300})

    assert res_window.success is True
    ws = res_window.evidence[0].metadata["window_stats"]
    assert ws["start_date"] == "2008-01-01"
    assert ws["start_value"] == pytest.approx(3.94)
    assert ws["end_date"] == "2009-06-01"
    assert ws["end_value"] == pytest.approx(0.21)
    assert ws["min_date"] == "2008-12-01"
    assert ws["min_value"] == pytest.approx(0.16)
    assert ws["max_date"] == "2008-01-01"
    assert ws["max_value"] == pytest.approx(3.94)
    assert ws["observation_count"] == 7
    assert ws["change_abs"] == pytest.approx(0.21 - 3.94)
    assert "Window (2008-01-01 to 2009-06-01, n=7):" in res_window.evidence[0].snippet
    assert "Window milestones:" in res_window.evidence[0].snippet

    assert res_300.success is True
    assert res_300.raw_payload["lookback_months"] == 300
    assert res_300.evidence[0].metadata["window_stats"]["observation_count"] == 9


def test_fred_empty_window_obs_safe_zero_count() -> None:
    stats = compute_fred_statistics(
        [("2024-01-01", 3.7), ("2025-01-01", 4.1)],
        start_date="2008-01-01",
        end_date="2008-12-31",
    )
    ws = stats["window_stats"]
    assert ws["observation_count"] == 0
    assert ws["start_value"] is None
    assert ws["end_value"] is None
    assert ws["change_abs"] is None
    assert ws["change_pct"] is None
    assert ws["min_value"] is None
    assert ws["max_value"] is None
    assert ws["mean_value"] is None

    transport = make_fred_transport(csv_rows=_sample_unrate_csv_rows())
    with httpx.Client(transport=transport) as client:
        tool = FredTool(client=client)
        result = tool.execute(
            {"series_id": "UNRATE", "start_date": "2008-01-01", "end_date": "2008-12-31"}
        )
    assert result.success is True
    assert result.evidence[0].metadata["window_stats"]["observation_count"] == 0
    assert "0 observations found in requested window" in result.evidence[0].snippet


@pytest.mark.parametrize(
    "bad_args",
    [
        {"series_id": "UNRATE", "start_date": "2008/01/01"},
        {"series_id": "UNRATE", "end_date": "2024-02-30"},
        {"series_id": "UNRATE", "start_date": "2020-05-01", "end_date": "2020-01-01"},
    ],
)
def test_fred_invalid_or_inverted_dates_return_validation_error(bad_args: dict[str, str]) -> None:
    transport = make_fred_transport(csv_rows=_sample_unrate_csv_rows())
    with httpx.Client(transport=transport) as client:
        tool = FredTool(client=client)
        result = tool.execute(bad_args)

    assert result.success is False
    assert result.error_type == "validation_error"


def test_fred_fetch_api_observations_covers_start_date() -> None:
    obs_params: list[dict[str, str]] = []

    def on_req(req: httpx.Request) -> None:
        if "/fred/series/observations" in str(req.url):
            obs_params.append(dict(req.url.params))

    transport = make_fred_transport(
        api_observations=[
            {"date": "2008-01-01", "value": "3.94"},
            {"date": "2009-01-01", "value": "0.15"},
            {"date": "2025-01-01", "value": "4.33"},
        ],
        on_request=on_req,
    )
    with httpx.Client(transport=transport) as client:
        tool = FredTool(fred_api_key="test_fred_key_xyz", client=client)
        result = tool.execute(
            {
                "series_id": "FEDFUNDS",
                "lookback_months": 24,
                "start_date": "2008-01-01",
                "end_date": "2009-12-31",
            }
        )

    assert result.success is True
    assert len(obs_params) == 1
    assert obs_params[0]["observation_start"] == "2008-01-01"

"""100% offline tests for WikipediaTool, ArxivTool, FredTool, and secret sanitization."""

from __future__ import annotations

import httpx
import pytest

from research_agent.config import Config
from research_agent.tools.arxiv import ArxivTool
from research_agent.tools.fred import FredTool
from research_agent.tools.reliability import FaultInjector
from research_agent.tools.wikipedia import WikipediaTool
from tests.conftest import (
    FakeClock,
    make_arxiv_transport,
    make_fred_transport,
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
    assert tool.canonical_key(None) == "query=|max=5|sort=relevance"  # type: ignore[arg-type]
    assert (
        tool.canonical_key({"query": "  Basel ", "max_results": 99, "sort_by": "invalid"})
        == "query=basel|max=10|sort=relevance"
    )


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

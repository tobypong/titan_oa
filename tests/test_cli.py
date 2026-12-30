"""100% offline CLI tests for agent.py."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

import agent as cli_agent
from research_agent.config import Config
from research_agent.tools.arxiv import ArxivTool
from research_agent.tools.fred import FredTool
from research_agent.tools.registry import ToolRegistry
from research_agent.tools.wikipedia import WikipediaTool
from research_agent.tracing import TraceStore
from tests.conftest import (
    FakeLLMProvider,
    make_arxiv_transport,
    make_fred_transport,
    make_wikipedia_transport,
)


def test_cli_list_tools_text_and_json(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_agent, "load_config", lambda: Config())

    rc_text = cli_agent.main(["--list-tools"])
    out_text = capsys.readouterr().out
    assert rc_text == 0
    assert "wikipedia" in out_text
    assert "arxiv" in out_text
    assert "openalex" in out_text
    assert "fred" in out_text

    rc_json = cli_agent.main(["--list-tools", "--json"])
    out_json = capsys.readouterr().out
    assert rc_json == 0
    parsed = json.loads(out_json)
    assert [item["name"] for item in parsed] == ["wikipedia", "arxiv", "openalex", "fred"]


def test_cli_end_to_end_and_trace_inspection(
    tmp_traces_dir: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli_agent, "load_config", lambda: Config(traces_dir=str(tmp_traces_dir)))

    with (
        httpx.Client(transport=make_wikipedia_transport()) as wiki_c,
        httpx.Client(transport=make_arxiv_transport()) as arxiv_c,
        httpx.Client(transport=make_fred_transport()) as fred_c,
    ):
        def fake_registry(cfg: Config) -> ToolRegistry:
            reg = ToolRegistry()
            reg.register(WikipediaTool(client=wiki_c))
            reg.register(ArxivTool(client=arxiv_c, min_interval_s=0.0))
            reg.register(FredTool(client=fred_c))
            return reg

        fake_llm = FakeLLMProvider(
            json_responses=[
                {
                    "action": "call_tool",
                    "reasoning": "Look up Basel III on Wikipedia.",
                    "tool_name": "wikipedia",
                    "tool_args": {"query": "Basel III", "max_results": 1},
                },
                {"action": "synthesize", "reasoning": "Done."},
                {
                    "claims": [
                        {
                            "claim": "Basel III sets capital adequacy rules.",
                            "cited_ids": ["1"],
                            "verdict": "supported",
                            "rationale": "Matches [1].",
                        }
                    ]
                },
            ],
            text_responses=[
                "## Answer\nBasel III sets capital adequacy rules [1].\n\n"
                "## Analysis & Caveats\nOffline test synthesis.\n\n"
                "## Sources\n1. https://en.wikipedia.org/wiki/Basel_III"
            ],
        )

        monkeypatch.setattr(cli_agent, "build_default_registry", fake_registry)
        monkeypatch.setattr(cli_agent, "create_llm_provider", lambda cfg: fake_llm)

        rc = cli_agent.main(["What is Basel III?", "--traces-dir", str(tmp_traces_dir), "--verbose"])
        stdout = capsys.readouterr().out
        assert rc == 0
        assert "## Answer" in stdout
        assert "## Sources" in stdout

    store = TraceStore(tmp_traces_dir)
    traces = store.list_traces()
    assert len(traces) == 1
    run_id = traces[0]["run_id"]
    saved_trace = store.get_trace(run_id)
    assert saved_trace is not None
    assert saved_trace["metadata"]["grounding_audit"]["passed"] is True

    # --list-traces
    rc_list = cli_agent.main(["--list-traces", "--traces-dir", str(tmp_traces_dir)])
    list_out = capsys.readouterr().out
    assert rc_list == 0
    assert run_id in list_out

    # --show-trace with unique prefix (text & json)
    rc_show = cli_agent.main(["--show-trace", run_id[:6], "--traces-dir", str(tmp_traces_dir)])
    show_out = capsys.readouterr().out
    assert rc_show == 0
    assert run_id in show_out

    rc_show_json = cli_agent.main(
        ["--show-trace", run_id[:6], "--traces-dir", str(tmp_traces_dir), "--json"]
    )
    show_json_out = capsys.readouterr().out
    assert rc_show_json == 0
    assert json.loads(show_json_out)["run_id"] == run_id

    # Missing trace -> exit 1
    rc_missing = cli_agent.main(["--show-trace", "missing999", "--traces-dir", str(tmp_traces_dir)])
    capsys.readouterr()
    assert rc_missing == 1


def test_cli_missing_api_key_exits_1_without_leaking_keys(
    tmp_traces_dir: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Ensure config has zero keys regardless of local .env
    monkeypatch.setattr(
        cli_agent,
        "load_config",
        lambda: Config(
            llm_provider="auto",
            gemini_api_key=None,
            groq_api_key=None,
            fred_api_key=None,
            traces_dir=str(tmp_traces_dir),
        ),
    )

    rc = cli_agent.main(["What is Basel III?", "--provider", "gemini", "--traces-dir", str(tmp_traces_dir)])
    captured = capsys.readouterr()
    assert rc == 1
    assert "GEMINI_API_KEY" in captured.err
    assert "AIza" not in captured.err
    assert "AIza" not in captured.out


@pytest.mark.parametrize("bad_threshold", ["1.5", "-0.1"])
def test_cli_invalid_confidence_threshold_exits_1(
    bad_threshold: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli_agent, "load_config", lambda: Config())

    rc = cli_agent.main(["What is Basel III?", "--confidence-threshold", bad_threshold])
    captured = capsys.readouterr()
    assert rc == 1
    assert "confidence-threshold" in captured.err


def test_cli_default_verify_and_auto_revise_fixes_unsupported_claim(
    tmp_traces_dir: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli_agent, "load_config", lambda: Config(traces_dir=str(tmp_traces_dir)))

    with httpx.Client(transport=make_wikipedia_transport()) as wiki_c:
        def fake_registry(cfg: Config) -> ToolRegistry:
            reg = ToolRegistry()
            reg.register(WikipediaTool(client=wiki_c))
            return reg

        fake_llm = FakeLLMProvider(
            json_responses=[
                {
                    "action": "call_tool",
                    "reasoning": "Look up Basel III on Wikipedia.",
                    "tool_name": "wikipedia",
                    "tool_args": {"query": "Basel III", "max_results": 1},
                },
                {"action": "synthesize", "reasoning": "Done."},
                {
                    "claims": [
                        {
                            "claim": "Basel III requires 25% CET1 capital.",
                            "cited_ids": ["1"],
                            "verdict": "unsupported",
                            "rationale": "Source [1] states 4.5% CET1, not 25%.",
                        }
                    ]
                },
                {
                    "claims": [
                        {
                            "claim": "Basel III requires 4.5% CET1 capital.",
                            "cited_ids": ["1"],
                            "verdict": "supported",
                            "rationale": "Matches source [1].",
                        }
                    ]
                },
            ],
            text_responses=[
                "## Answer\nBasel III requires 25% CET1 capital [1].\n\n"
                "## Analysis & Caveats\nInitial draft.\n\n"
                "## Sources\n- [1] Basel III — https://en.wikipedia.org/wiki/Basel_III",
                "## Answer\nBasel III requires 4.5% CET1 capital [1].\n\n"
                "## Analysis & Caveats\nRevised to match source.\n\n"
                "## Sources\n- [1] Basel III — https://en.wikipedia.org/wiki/Basel_III",
            ],
        )

        monkeypatch.setattr(cli_agent, "build_default_registry", fake_registry)
        monkeypatch.setattr(cli_agent, "create_llm_provider", lambda cfg: fake_llm)

        rc = cli_agent.main(["What is Basel III?", "--traces-dir", str(tmp_traces_dir)])
        stdout = capsys.readouterr().out
        assert rc == 0
        assert "4.5% CET1" in stdout
        assert "25% CET1" not in stdout
        assert "Audit: PASS (1/1) (revised)" in stdout

    store = TraceStore(tmp_traces_dir)
    traces = store.list_traces()
    assert len(traces) == 1
    saved = store.get_trace(traces[0]["run_id"])
    assert saved is not None
    assert saved["metadata"]["grounding_revised"] is True
    assert saved["metadata"]["initial_grounding_audit"]["passed"] is False
    assert saved["metadata"]["grounding_audit"]["passed"] is True
    assert saved["citation_verification"]["grounded_ratio"] == 1.0


def test_cli_no_verify_skips_semantic_verifier(
    tmp_traces_dir: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli_agent, "load_config", lambda: Config(traces_dir=str(tmp_traces_dir)))

    with httpx.Client(transport=make_wikipedia_transport()) as wiki_c:
        def fake_registry(cfg: Config) -> ToolRegistry:
            reg = ToolRegistry()
            reg.register(WikipediaTool(client=wiki_c))
            return reg

        fake_llm = FakeLLMProvider(
            json_responses=[
                {
                    "action": "call_tool",
                    "reasoning": "Look up Basel III on Wikipedia.",
                    "tool_name": "wikipedia",
                    "tool_args": {"query": "Basel III", "max_results": 1},
                },
                {"action": "synthesize", "reasoning": "Done."},
            ],
            text_responses=[
                "## Answer\nBasel III sets capital adequacy rules [1].\n\n"
                "## Analysis & Caveats\nOffline test synthesis.\n\n"
                "## Sources\n- [1] Basel III — https://en.wikipedia.org/wiki/Basel_III"
            ],
        )

        monkeypatch.setattr(cli_agent, "build_default_registry", fake_registry)
        monkeypatch.setattr(cli_agent, "create_llm_provider", lambda cfg: fake_llm)

        rc = cli_agent.main(["What is Basel III?", "--no-verify", "--traces-dir", str(tmp_traces_dir)])
        stdout = capsys.readouterr().out
        assert rc == 0
        assert "## Answer" in stdout
        assert "Audit:" not in stdout

    store = TraceStore(tmp_traces_dir)
    traces = store.list_traces()
    assert len(traces) == 1
    saved = store.get_trace(traces[0]["run_id"])
    assert saved is not None
    assert "grounding_audit" not in saved["metadata"]

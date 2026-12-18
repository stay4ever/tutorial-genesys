"""Tests for pipeline reliability: auth errors, stale output, topic filtering."""

from __future__ import annotations

import asyncio
import json
import subprocess
from types import SimpleNamespace

import pytest

from tutorial_genesys.agents.orchestrator import GenerationResult, Orchestrator, PipelineResult
from tutorial_genesys.config.settings import get_settings
from tutorial_genesys.delivery.latest import clear_latest, latest_path, write_latest
from tutorial_genesys.integration import claude_cli_client as cc
from tutorial_genesys.integration.claude_cli_client import (
    ClaudeAuthError,
    ClaudeCLIClient,
    ClaudeCLIError,
)
from tutorial_genesys.integration.hunter_client import HunterTutorial
from tutorial_genesys.integration.relevance import is_ai_relevant, is_awesome_list
from tutorial_genesys.integration.topic_selector import filter_relevant, filter_to_latest_run
from tutorial_genesys.models.tutorial_content import TutorialContent

AUTH_JSON = json.dumps(
    {"is_error": True, "result": "Failed to authenticate: OAuth session expired and could not be refreshed"}
)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    for var in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_BACKEND"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path / "output"))
    monkeypatch.chdir(tmp_path)  # no .env picked up
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _fake_run(stdout="", stderr="", returncode=0, capture=None):
    def run(cmd, **kwargs):
        if capture is not None:
            capture.update(kwargs)
        return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)

    return run


def _cli(monkeypatch, **kwargs):
    monkeypatch.setattr(cc.shutil, "which", lambda b: "/usr/bin/claude")
    return ClaudeCLIClient(**kwargs)


class TestClient:
    def test_auth_failure_surfaces_real_message(self, monkeypatch):
        client = _cli(monkeypatch)
        monkeypatch.setattr(cc.subprocess, "run", _fake_run(AUTH_JSON, returncode=1))
        with pytest.raises(ClaudeAuthError) as exc:
            client.preflight("m")
        assert "OAuth session expired" in str(exc.value)

    def test_other_failure_is_not_auth(self, monkeypatch):
        client = _cli(monkeypatch)
        monkeypatch.setattr(
            cc.subprocess, "run", _fake_run(json.dumps({"result": "overloaded"}), returncode=1)
        )
        with pytest.raises(ClaudeCLIError) as exc:
            client.preflight("m")
        assert not isinstance(exc.value, ClaudeAuthError)

    def test_long_error_is_not_truncated(self, monkeypatch):
        client = _cli(monkeypatch)
        long = "x" * 3000 + " tail-marker"
        monkeypatch.setattr(cc.subprocess, "run", _fake_run("", stderr=long, returncode=1))
        with pytest.raises(ClaudeCLIError) as exc:
            client.preflight("m")
        assert "x" * 2000 in str(exc.value)

    def test_success_and_oauth_token_passthrough(self, monkeypatch):
        client = _cli(monkeypatch, oauth_token="tok-123")
        seen: dict = {}
        monkeypatch.setattr(
            cc.subprocess, "run", _fake_run(json.dumps({"result": "ok"}), capture=seen)
        )
        client.preflight("m")
        assert seen["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-123"

    def test_api_backend_selected_with_key(self):
        client = ClaudeCLIClient(api_key="sk-ant-test")
        assert client.backend == "api"

    def test_cli_backend_without_key(self, monkeypatch):
        assert _cli(monkeypatch).backend == "cli"

    def test_api_backend_requires_key(self):
        with pytest.raises(ClaudeCLIError):
            ClaudeCLIClient(backend="api", api_key="")

    def test_invalid_backend(self):
        with pytest.raises(ClaudeCLIError):
            ClaudeCLIClient(backend="bogus")


class TestRelevance:
    @pytest.mark.parametrize(
        "text",
        ["Claude reveals ECDSA curve origins", "Nvidia acquires Hugging Face", "Building RAG agents"],
    )
    def test_relevant(self, text):
        assert is_ai_relevant(text)

    @pytest.mark.parametrize(
        "text", ["Gmail Send as ends January 2027", "Get a Cable Modem Go to Jail (1999)"]
    )
    def test_irrelevant(self, text):
        assert not is_ai_relevant(text)

    def test_awesome_lists(self):
        assert is_awesome_list("punkpeye/awesome-remote-mcp-servers")
        assert is_awesome_list("x", "https://github.com/a/awesome-ai-plugins")
        assert not is_awesome_list("Awesome tutorial on agents")


def _ht(title, topic="", discovered_at="", url="https://x/y", summary="", tags=None):
    return HunterTutorial(
        id=title, title=title, url=url, source="s", author="", topic=topic, difficulty="d",
        content_type="article", summary=summary, quality_score=1, trending_score=1,
        final_rank=1, tags=tags or [], engagement={}, discovered_at=discovered_at,
    )


class TestTopicFiltering:
    def test_filter_relevant_drops_offtopic_and_awesome(self):
        items = [
            _ht("LLM agents guide", topic="agents"),
            _ht("Gmail Send as ends", topic="email"),
            _ht("awesome-llm-list", topic="llm", url="https://github.com/a/awesome-llm"),
        ]
        kept = filter_relevant(items, 1.0)
        assert [t.title for t in kept] == ["LLM agents guide"]

    def test_latest_run_window(self):
        items = [
            _ht("new", discovered_at="2026-11-30T10:00:00"),
            _ht("recent", discovered_at="2026-11-29T10:00:00"),
            _ht("old", discovered_at="2026-04-01T10:00:00"),
        ]
        kept = filter_to_latest_run(items, 3)
        assert {t.title for t in kept} == {"new", "recent"}

    def test_no_timestamps_keeps_everything(self):
        items = [_ht("a"), _ht("b")]
        assert filter_to_latest_run(items, 3) == items


class TestLatestFile:
    def _tutorial(self):
        return TutorialContent(topic="RAG", title="Building RAG", markdown_body="word " * 600)

    def test_write_includes_timestamp_and_html(self, tmp_path):
        path = write_latest(tmp_path, [(self._tutorial(), "<html>x</html>")])
        data = json.loads(path.read_text())
        assert data["generated_at"] and data["run_id"]
        assert data["tutorials"][0]["content_html"] == "<html>x</html>"
        assert "markdown_body" not in data["tutorials"][0]

    def test_nothing_written_without_tutorials(self, tmp_path):
        assert write_latest(tmp_path, []) is None
        assert not latest_path(tmp_path).exists()

    def test_clear_removes_stale_file(self, tmp_path):
        write_latest(tmp_path, [(self._tutorial(), "<html/>")])
        clear_latest(tmp_path)
        assert not latest_path(tmp_path).exists()


class _FakeClient:
    def __init__(self, exc=None):
        self.exc = exc

    def preflight(self, model):
        if self.exc:
            raise self.exc


def _orchestrator(client, candidates=()):
    orch = Orchestrator.__new__(Orchestrator)
    orch.researcher = SimpleNamespace(client=client, model="m")

    async def select_topics(max_topics):
        return list(candidates)

    orch.topic_selector = SimpleNamespace(select_topics=select_topics)
    return orch


class TestOrchestrator:
    def test_preflight_auth_failure_is_fatal_and_clears_stale_file(self, tmp_path):
        out = get_settings().output_path
        write_latest(out, [(TutorialContent(topic="t", title="Old"), "<html/>")])
        orch = _orchestrator(_FakeClient(ClaudeAuthError("OAuth session expired")))
        result = asyncio.run(orch.run(max_tutorials=3))
        assert result.fatal_kind == "auth"
        assert "OAuth session expired" in result.fatal_error
        assert result.exit_code == 2
        assert not latest_path(out).exists()

    def test_no_topics_is_non_zero(self):
        orch = _orchestrator(_FakeClient(), candidates=[])
        result = asyncio.run(orch.run())
        assert result.fatal_kind == "no_topics"
        assert result.exit_code == 2

    def test_all_failed_exit_code(self):
        result = PipelineResult(results=[GenerationResult(topic="a", error="x")])
        assert result.exit_code == 1

    def test_success_exit_code(self):
        result = PipelineResult(results=[GenerationResult(topic="a", success=True)])
        assert result.exit_code == 0

    def test_generate_one_classifies_auth_error(self):
        orch = _orchestrator(_FakeClient())

        def research(topic, source_tutorials):
            raise ClaudeAuthError("expired")

        orch.researcher = SimpleNamespace(research=research)
        cand = SimpleNamespace(topic="t", source_tutorials=[])
        res = orch._generate_one(cand)
        assert res.error_kind == "auth" and not res.success

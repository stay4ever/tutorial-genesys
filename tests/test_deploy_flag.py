import asyncio
from types import SimpleNamespace

import pytest

from tutorial_genesys.agents.orchestrator import GenerationResult, Orchestrator
from tutorial_genesys.config import settings


@pytest.mark.parametrize(
    "requested, key, expected",
    [
        (False, "key", False),
        (None, "key", True),
        (None, "", False),
        (True, "", True),
    ],
)
def test_deploy_choice(monkeypatch, tmp_path, requested, key, expected):
    """An explicit no-deploy wins over a configured PULSE_API_KEY."""
    monkeypatch.setattr(
        settings,
        "get_settings",
        lambda: SimpleNamespace(pulse_api_key=key, output_path=tmp_path),
    )
    orch = Orchestrator()
    seen = []

    async def select_topics(max_topics):
        return [SimpleNamespace(topic="t")]

    def generate_one(candidate, deploy=False):
        seen.append(deploy)
        return GenerationResult(topic="t", error="stubbed")

    monkeypatch.setattr(orch.researcher.client, "preflight", lambda model: None)
    monkeypatch.setattr(orch.topic_selector, "select_topics", select_topics)
    monkeypatch.setattr(orch, "_generate_one", generate_one)

    asyncio.run(orch.run(max_tutorials=1, deploy=requested))

    assert seen == [expected]

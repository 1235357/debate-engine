"""Exercise the two browser routes up to the point of making a model call."""

from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from debate_engine.api.server import app


@pytest.mark.parametrize("task", ["CODE_REVIEW", "ARCHITECTURE_DECISION", "RAG_VALIDATION", "AUTO"])
@pytest.mark.parametrize("comment", ["", "# test\n"])
def test_same_text_reaches_the_requested_route(task, comment):
    text = "  def f(x):\n      return x\n" + comment
    path = "/api/quick-critique"
    body = {"content": text, "task_type": task}
    if task == "AUTO":
        path = "/api/chat"
        body = {"messages": [{"role": "user", "content": text}], "model": "test-model"}

    engine = AsyncMock()
    # Stop once the real handler has created its config. No model or provider is needed.
    engine.critique.side_effect = HTTPException(418, "config captured")
    with (
        patch("debate_engine.api.server.get_quick_engine", return_value=engine),
        patch("debate_engine.api.server.QuickCritiqueEngine", return_value=engine),
        patch("debate_engine.api.server.ProviderConfig.from_env"),
        patch("debate_engine.api.server.get_key_manager"),
    ):
        response = TestClient(app).post(path, json=body)
    assert response.status_code == 418
    engine.critique.assert_awaited_once()
    config = engine.critique.await_args.args[0]
    assert config.content == text
    assert config.task_type.value == task


@pytest.mark.parametrize("url", ["/api/quick-critique", "/api/chat"])
@pytest.mark.parametrize("b_readable", [False, True])
def test_browser_receives_the_observed_counts_without_provider_payloads(url, b_readable):
    """Use the real handlers and orchestration. Replace only individual model calls."""
    from debate_engine.orchestration import QuickCritiqueEngine
    from debate_engine.providers.config import ProviderConfig
    from debate_engine.providers.llm_provider import CallResult
    from tests.test_orchestration import _make_valid_critique

    engine = QuickCritiqueEngine(ProviderConfig())
    calls = []

    async def respond(*, role_type, **kwargs):
        calls.append(role_type)
        if role_type == "critic_b" and b_readable:
            item = _make_valid_critique("NAME_TO_EXCLUDE").model_copy(update={"raw_response": "RAW_TO_EXCLUDE"})
            return item, CallResult(status="SUCCESS")
        if role_type in ("critic_a", "critic_b"):
            return "RAW_TO_EXCLUDE", CallResult(status="PARSE_FAILED")
        return None, CallResult(status="ROLE_FAILED")

    content = "Explain what happens when only B replies with a structured review."
    data = (
        {"content": content, "task_type": "CODE_REVIEW"}
        if url.endswith("critique")
        else {"messages": [{"role": "user", "content": content}]}
    )
    with (
        patch.object(engine.provider, "call", side_effect=respond),
        patch("debate_engine.api.server.QuickCritiqueEngine", return_value=engine),
        patch("debate_engine.api.server.get_key_manager"),
        patch("debate_engine.api.server.ProviderConfig.from_env", return_value=ProviderConfig()),
        patch("debate_engine.api.server.get_quick_engine", return_value=engine),
    ):
        response = TestClient(app).post(url, json=data)
    assert response.status_code == 200
    result = response.json()
    metadata = result["debate_metadata"]
    assert metadata["qualifying_reviews"] == 2
    assert metadata["readable_critiques"] == len(result["critiques_summary"]) == int(b_readable)
    assert metadata["termination_reason"] == ("JUDGE_FAILED" if b_readable else "NO_READABLE_CRITIQUES")
    assert result["partial_return"] == b_readable
    assert calls.count("judge") == int(b_readable)
    assert "TO_EXCLUDE" not in response.text
    assert "raw_response" not in response.text

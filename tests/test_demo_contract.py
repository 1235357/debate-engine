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

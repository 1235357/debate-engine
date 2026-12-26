"""Exercise the real parse fallback without contacting a model."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from debate_engine.orchestration import QuickCritiqueEngine
from debate_engine.providers.config import ProviderConfig
from debate_engine.providers.llm_provider import CallResult
from debate_engine.schemas import (
    ConsensusSchema,
    CritiqueSchema,
    DebateMetadata,
    ProviderMode,
    TaskType,
    TerminationReason,
)
from tests.test_orchestration import _make_config, _make_valid_critique


async def _run(replies: dict[str, CritiqueSchema | str], *, enable_da: bool = True) -> tuple[ConsensusSchema, list[str]]:
    """Keep provider parsing intact. Stub only model completion and cost lookup."""
    engine = QuickCritiqueEngine(ProviderConfig(max_transport_retries=0, max_parse_retries=0))
    config = _make_config(
        enable_devil_advocate=enable_da,
        custom_role_prompts={"ROLE_A": "review-a", "ROLE_B": "review-b", "DA_ROLE": "review-da"},
    )
    summaries: list[str] = []

    async def complete(params: dict[str, Any], response_model: type) -> Any:
        if response_model is ConsensusSchema:
            summaries.append(params["messages"][-1]["content"])
            return ConsensusSchema(
                final_conclusion="A synthetic judgment.",
                consensus_confidence=0.72,
                disagreement_confirmation="The synthetic reviewers agreed.",
                debate_metadata=DebateMetadata(
                    task_type=TaskType.CODE_REVIEW,
                    provider_mode=ProviderMode.STABLE,
                    quorum_achieved=True,
                    termination_reason=TerminationReason.COMPLETED,
                ),
            )
        prompt = params["messages"][0]["content"]
        if prompt in replies:
            value = replies[prompt]
            return (value, None) if isinstance(value, str) else value
        if not enable_da:
            return _make_valid_critique("ROLE_C")
        raise ValueError("Synthetic role failure")

    with (
        patch.object(engine.provider, "_acompletion", side_effect=complete),
        patch.object(engine.provider, "_track_cost", return_value=0.0),
    ):
        result = await engine.critique(config)
    return result, summaries


@pytest.mark.asyncio
async def test_zero_reviews_should_report_quorum_failure_without_schema_error() -> None:
    result, summaries = await _run({})
    assert not summaries
    assert result.debate_metadata.termination_reason is TerminationReason.QUORUM_FAILED
    assert not result.critiques_summary
    assert result.partial_return is False
    assert result.consensus_confidence == 0.0


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["invalid-json", ""])
async def test_unparseable_reply_must_not_become_a_critique(raw: str) -> None:
    result, summaries = await _run({"review-a": _make_valid_critique(), "review-b": raw})
    assert all(isinstance(item, CritiqueSchema) for item in result.critiques_summary)
    assert len(result.critiques_summary) == 1
    assert len(summaries) == 1
    assert "Readable critiques: 1/3" in summaries[0]
    assert result.debate_metadata.qualifying_reviews == 2
    assert result.debate_metadata.readable_critiques == 1
    assert all("[Unknown]" not in summary for summary in summaries)
    ConsensusSchema.model_validate(result.model_dump())


@pytest.mark.asyncio
async def test_disabling_devil_advocate_still_dispatches_three_reviewers() -> None:
    result, summaries = await _run(
        {"review-a": _make_valid_critique("ROLE_A"), "review-b": _make_valid_critique("ROLE_B")},
        enable_da=False,
    )
    assert len(summaries) == 1
    assert len(result.critiques_summary) == 3
    assert all(not item.is_devil_advocate for item in result.critiques_summary)


@pytest.mark.asyncio
async def test_no_usable_critique_blocks_judgment_even_with_three_replies() -> None:
    result, summaries = await _run({"review-a": "", "review-b": "unusable", "review-da": "{}"})
    assert not summaries
    assert not result.partial_return and result.consensus_confidence == 0
    assert result.debate_metadata.termination_reason is TerminationReason.NO_READABLE_CRITIQUES
    assert result.debate_metadata.qualifying_reviews == 3
    assert result.debate_metadata.readable_critiques == 0
    assert result.critiques_summary == []
    assert ConsensusSchema.model_validate_json(result.model_dump_json()) == result


@pytest.mark.asyncio
async def test_role_assignment_survives_contradictory_model_labels() -> None:
    a = _make_valid_critique("DA_ROLE", is_da=True).model_copy(update={"raw_response": "raw-a"})
    da = _make_valid_critique("ROLE_B").model_copy(update={"raw_response": "raw-b"})
    result, summaries = await _run({"review-a": a, "review-da": da})
    assert [c.is_devil_advocate for c in result.critiques_summary] == [False, True]
    assert "Critic Beta [DA]" in summaries[0]
    assert not any(c.raw_response for c in result.critiques_summary)
    assert a.raw_response == "raw-a" and a.role_id == "DA_ROLE"


@pytest.mark.asyncio
async def test_budget_stop_after_generation_preserves_only_anonymous_evidence() -> None:
    engine = QuickCritiqueEngine(ProviderConfig())
    calls = []

    async def respond(*, role_type: str, **kwargs: Any) -> tuple[CritiqueSchema, CallResult]:
        calls.append(role_type)
        engine.provider._cost_accumulated += 0.02
        return _make_valid_critique("revealing name"), CallResult(status="SUCCESS", model_used="test")

    with patch.object(engine.provider, "call", side_effect=respond):
        result = await engine.critique(_make_config(cost_budget_usd=0.05))
    assert len(calls) == 3 and "judge" not in calls
    assert result.debate_metadata.termination_reason is TerminationReason.COST_BUDGET_EXCEEDED
    assert result.partial_return
    assert result.debate_metadata.qualifying_reviews == result.debate_metadata.readable_critiques == 3
    assert [c.role_id for c in result.critiques_summary] == ["Critic Alpha", "Critic Beta", "Critic Gamma"]

"""Exercise the public debate job with scripted replies and no external services."""

from __future__ import annotations

import asyncio
from collections import Counter
from typing import Any
from unittest.mock import patch

import pytest

from debate_engine.orchestration import DebateOrchestrator
from debate_engine.providers.config import ProviderConfig
from debate_engine.providers.llm_provider import CallResult
from debate_engine.schemas import (
    ConsensusSchema,
    ConvergenceMode,
    CritiqueSchema,
    DebateConfigSchema,
    DebateMetadata,
    DefectType,
    FixKind,
    JobStatus,
    ProposalSchema,
    ProviderMode,
    Severity,
    TaskType,
    TerminationReason,
)

pytestmark = pytest.mark.asyncio

Reply = tuple[Any, CallResult]
FAILED = (None, CallResult(status="ROLE_FAILED"))
UNPARSED = ("broken-review", CallResult(status="PARSE_FAILED", raw_response="broken-review"))
FIRST = "The retry path can submit a payment twice."
SECOND = "The order table lacks a unique constraint."
REVISED = "The new key expires before the retry window."


def _review(evidence: str, *, claims_da: bool = False) -> Reply:
    # Model-supplied identities and raw text must stay out of the anonymous record.
    return CritiqueSchema(
        target_area="Payment retries",
        defect_type=DefectType.MISSING_CONSIDERATION,
        severity=Severity.MAJOR,
        evidence=evidence,
        suggested_fix="Check the key before attempting a second charge.",
        fix_kind=FixKind.CONCRETE_FIX,
        confidence=0.8,
        role_id="untrusted-name",
        is_devil_advocate=claims_da,
        raw_response="untrusted-raw-content",
    ), CallResult()


async def _run(
    *rounds: dict[str, Reply],
    manual: bool = False,
    judge_fails: bool = False,
    enable_da: bool = True,
    proposal_cost: float = 0,
) -> tuple[ConsensusSchema, str | None, list[str]]:
    """Return the public result and the user messages actually sent to the judge and revisers."""
    config = DebateConfigSchema(
        content="Retry a payment after a timeout.",
        task_type=TaskType.CODE_REVIEW,
        convergence_mode=ConvergenceMode.MANUAL if manual else ConvergenceMode.CRITICAL_CLEARED,
        enable_devil_advocate=enable_da,
        cost_budget_usd=0.75,
    )
    saved = []
    with patch("debate_engine.orchestration.debate.RedisStorage") as storage:
        storage.return_value.list_jobs.return_value = []
        # Mock.call_args would keep the same mutable job across all writes.
        storage.return_value.save_job.side_effect = lambda job: saved.append((job.job_id, job.status, job.progress_pct))
        engine = DebateOrchestrator(ProviderConfig())

    review_number: Counter[str] = Counter()

    async def respond(*, role_type: str, response_model: type, **kwargs: Any) -> Reply:
        if response_model is ProposalSchema:
            engine.provider._cost_accumulated += proposal_cost
            proposal = ProposalSchema(role_id=role_type, core_claim="Use a retry key.", confidence_level=0.7)
            return proposal, CallResult(cost_usd=proposal_cost)
        if response_model is CritiqueSchema:
            index = review_number[role_type]
            review_number[role_type] += 1
            # Make unexpected extra reviews observable in the request trace, even if the job catches exceptions.
            return rounds[index][role_type] if index < len(rounds) else FAILED
        if judge_fails:
            return FAILED
        return ConsensusSchema(
            final_conclusion="Extend the retry key lifetime.",
            consensus_confidence=0.71,
            disagreement_confirmation="The retry window needs a documented limit.",
            debate_metadata=DebateMetadata(
                task_type=TaskType.CODE_REVIEW,
                provider_mode=ProviderMode.STABLE,
                quorum_achieved=True,
                termination_reason=TerminationReason.COMPLETED,
            ),
        ), CallResult()

    with patch.object(engine.provider, "call", side_effect=respond) as provider:
        job_id = await engine.submit(config)
        try:
            async with asyncio.timeout(3):
                while (status := await engine.get_status(job_id)).status in (JobStatus.PENDING, JobStatus.RUNNING):
                    await asyncio.sleep(0)
            result = await engine.get_result(job_id)
        finally:
            engine._cleanup_task.cancel()
            await engine._cleanup_task

    assert provider.call_count == provider.await_count
    calls = [call.kwargs for call in provider.await_args_list]
    roles = {"critic_a", "critic_b", "devil_advocate" if enable_da else "critic_c"}
    revisions = []
    # Proposals always run. A budget stop may prevent the entire first review batch.
    for index in range(max(1, len(rounds))):
        for model in (ProposalSchema, CritiqueSchema) if rounds else (ProposalSchema,):
            batch, calls = calls[:3], calls[3:]
            assert {call["role_type"] for call in batch} == roles
            assert all(call["response_model"] is model for call in batch)
            if index == 1 and model is ProposalSchema:
                revisions = [call["messages"][0]["content"] for call in batch]

    judge = None
    if calls:
        assert len(calls) == 1, [(call["role_type"], call["response_model"].__name__) for call in calls]
        request = calls[0]
        assert request["role_type"] == "judge" and request["response_model"] is ConsensusSchema
        judge = request["messages"][0]["content"]
        assert not any(name in judge for name in ("ROLE_A", "ROLE_B", "ROLE_C", "DA_ROLE", "untrusted-name", "untrusted-raw-content"))

    assert status.status is JobStatus.DONE, status.error
    assert saved[-1] == (job_id, "DONE", 100)
    assert isinstance(result, ConsensusSchema) and result == status.result
    assert result.debate_metadata.job_id == job_id
    assert status.current_round == result.debate_metadata.rounds_completed == max(1, len(rounds))
    return result, judge, revisions


def _assert_result(result: ConsensusSchema, reason: str, qualifying: int, readable: int) -> None:
    # A model_copy update can bypass validation. Check the public payload independently.
    assert ConsensusSchema.model_validate_json(result.model_dump_json()) == result
    metadata = result.debate_metadata
    assert metadata.termination_reason.value == reason
    assert metadata.qualifying_reviews == qualifying
    assert metadata.readable_critiques == len(result.critiques_summary) == readable
    assert metadata.quorum_achieved is (reason == "COMPLETED")
    assert result.partial_return is (reason != "COMPLETED" and readable > 0)
    if reason == "COMPLETED":
        assert result.final_conclusion == "Extend the retry key lifetime."
        assert result.consensus_confidence == 0.71
    else:
        assert result.consensus_confidence == 0
    assert [item.role_id for item in result.critiques_summary] == ["Critic Alpha", "Critic Beta", "Critic Gamma"][:readable]
    assert all(item.raw_response is None for item in result.critiques_summary)


async def test_three_failed_reviews_return_a_valid_empty_result() -> None:
    result, judge, _ = await _run(dict(critic_a=FAILED, critic_b=FAILED, devil_advocate=FAILED))
    assert judge is None
    _assert_result(result, "QUORUM_FAILED", 0, 0)


async def test_two_unreadable_replies_stop_even_a_manual_debate_before_revision() -> None:
    result, judge, revisions = await _run(dict(critic_a=UNPARSED, critic_b=UNPARSED, devil_advocate=FAILED), manual=True)
    assert judge is None and not revisions
    _assert_result(result, "NO_READABLE_CRITIQUES", 2, 0)


async def test_one_readable_critique_and_one_parse_failure_reach_the_judge() -> None:
    result, judge, _ = await _run(dict(critic_a=UNPARSED, critic_b=_review(FIRST, claims_da=True), devil_advocate=FAILED))
    assert judge is not None and FIRST in judge
    assert "[Unknown]" not in judge and "broken-review" not in judge
    assert "[Critic Alpha]" in judge and "Total DA critiques: 0" in judge
    assert "Qualifying review calls: 2/3" in judge and "Readable critiques: 1/3" in judge
    _assert_result(result, "COMPLETED", 2, 1)
    assert result.critiques_summary[0].evidence == FIRST
    assert not result.critiques_summary[0].is_devil_advocate


async def test_failed_judgment_retains_both_reviews_and_the_scheduled_advocate() -> None:
    result, judge, _ = await _run(dict(critic_a=FAILED, critic_b=_review(FIRST), devil_advocate=_review(SECOND)), judge_fails=True)
    assert judge is not None and FIRST in judge and SECOND in judge
    assert "[Critic Beta [DA]]" in judge and "Total DA critiques: 1" in judge
    _assert_result(result, "JUDGE_FAILED", 2, 2)
    assert [(c.evidence, c.is_devil_advocate) for c in result.critiques_summary] == [(FIRST, False), (SECOND, True)]


async def test_proposals_exhaust_budget_before_any_review_call() -> None:
    result, judge, _ = await _run(proposal_cost=0.25)
    assert judge is None and result.debate_metadata.total_cost_usd == 0.75
    _assert_result(result, "COST_BUDGET_EXCEEDED", 0, 0)


async def test_judge_receives_only_final_reviews_and_separate_round_counts() -> None:
    wrong_type = ProposalSchema(role_id="untrusted-name", core_claim="Unverified alternative", confidence_level=0.5)
    result, judge, revisions = await _run(
        dict(critic_a=_review(FIRST), critic_b=UNPARSED, devil_advocate=_review(SECOND)),
        dict(critic_a=FAILED, critic_b=(wrong_type, CallResult()), devil_advocate=_review(REVISED)),
        manual=True,
    )
    assert len(revisions) == 3
    for message in revisions:
        assert FIRST in message and SECOND in message and "Critic Alpha" in message and "Critic Beta" in message
        assert not any(label in message for label in ("[?]", "broken-review", "untrusted-name", "untrusted-raw-content"))
    assert judge is not None and REVISED in judge and FIRST not in judge and SECOND not in judge
    assert "Unverified alternative" not in judge and "[Unknown]" not in judge
    assert "Round 1: 2 critiques, quorum=met, 3 qualifying calls" in judge
    assert "Round 2: 1 critique, quorum=met, 2 qualifying calls" in judge
    assert "Qualifying review calls: 2/3" in judge and "Readable critiques: 1/3" in judge
    _assert_result(result, "COMPLETED", 2, 1)
    assert result.critiques_summary[0].evidence == REVISED


async def test_first_round_cannot_supply_missing_votes_in_the_second() -> None:
    result, judge, _ = await _run(
        dict(critic_a=_review(FIRST), critic_b=UNPARSED, devil_advocate=_review(SECOND)),
        dict(critic_a=FAILED, critic_b=FAILED, devil_advocate=_review(REVISED)),
        manual=True,
    )
    assert judge is None
    _assert_result(result, "QUORUM_FAILED", 1, 1)
    assert result.critiques_summary[0].evidence == REVISED


async def test_regular_third_seat_participates_without_an_advocate() -> None:
    result, judge, _ = await _run(
        dict(critic_a=_review(FIRST), critic_b=_review(SECOND), critic_c=_review(REVISED, claims_da=True)),
        enable_da=False,
    )
    assert judge is not None and REVISED in judge and "Total DA critiques: 0" in judge
    _assert_result(result, "COMPLETED", 3, 3)
    assert not any(review.is_devil_advocate for review in result.critiques_summary)


async def test_failed_parse_cannot_supply_a_critique_even_if_payload_is_typed() -> None:
    invalid, _ = _review(SECOND)
    failed_parse = invalid.model_copy(update={"severity": Severity.CRITICAL}), CallResult(status="PARSE_FAILED")
    result, judge, _ = await _run(dict(critic_a=failed_parse, critic_b=_review(FIRST), devil_advocate=FAILED))
    assert judge is not None and FIRST in judge and SECOND not in judge
    _assert_result(result, "COMPLETED", 2, 1)

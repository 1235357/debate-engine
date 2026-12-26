"""Tests for the orchestration layer.

Tests QuickCritiqueEngine and DebateOrchestrator with mocked LLM provider
calls to verify quorum logic, anonymization, consensus building, and
cost budget enforcement.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from debate_engine.orchestration import DebateOrchestrator, QuickCritiqueEngine
from debate_engine.orchestration.base import (
    anonymize_critiques,
    build_judge_summary,
    check_quorum,
    generate_request_id,
)
from debate_engine.providers.config import ProviderConfig
from debate_engine.providers.llm_provider import CallResult
from debate_engine.schemas import (
    ConsensusSchema,
    CritiqueConfigSchema,
    CritiqueSchema,
    DebateConfigSchema,
    DebateMetadata,
    DefectType,
    FixKind,
    JobStatus,
    ProviderMode,
    Severity,
    TaskType,
    TerminationReason,
)

# ===================================================================
# Helpers
# ===================================================================


def _make_valid_critique(
    role_id: str = "ROLE_A",
    severity: Severity = Severity.MAJOR,
    is_da: bool = False,
) -> CritiqueSchema:
    """Create a valid CritiqueSchema for testing."""
    return CritiqueSchema(
        target_area="The introduction section of the proposal",
        defect_type=DefectType.LOGICAL_FALLACY,
        severity=severity,
        evidence="The argument claims X implies Y, but there is no supporting data.",
        suggested_fix="Add statistical evidence or remove the causal claim.",
        fix_kind=FixKind.CONCRETE_FIX,
        confidence=0.85,
        role_id=role_id,
        is_devil_advocate=is_da,
    )


def _make_config(
    content: str = "This is a well-structured proposal for the new API endpoint.",
    **kwargs: Any,
) -> CritiqueConfigSchema:
    return CritiqueConfigSchema(content=content, **kwargs)


def _make_call_result(
    status: str = "SUCCESS",
    cost_usd: float = 0.005,
    model_used: str = "openai/gpt-4o-mini",
    error_message: str | None = None,
) -> CallResult:
    return CallResult(
        status=status,
        cost_usd=cost_usd,
        latency_ms=100.0,
        model_used=model_used,
        parse_attempts=1,
        raw_response=None,
        error_message=error_message,
    )


# ===================================================================
# QuickCritiqueEngine tests
# ===================================================================


async def _run_review(
    *,
    critic_a: tuple[CritiqueSchema | None, CallResult],
    critic_b: tuple[CritiqueSchema | None, CallResult],
    devil_advocate: tuple[CritiqueSchema | None, CallResult],
    judge_fails: bool = False,
) -> tuple[ConsensusSchema, str | None]:
    """Dispatch by role and capture the judge's input independently of the result."""
    engine = QuickCritiqueEngine(ProviderConfig(timeout_seconds=10.0))
    replies = {"critic_a": critic_a, "critic_b": critic_b, "devil_advocate": devil_advocate}

    async def respond(*, role_type: str, **kwargs: Any) -> tuple[Any, CallResult]:
        if role_type != "judge":
            return replies[role_type]
        if judge_fails:
            return None, _make_call_result("ROLE_FAILED", error_message="Judge unavailable")
        judgment = ConsensusSchema(
            final_conclusion="Revise the causal claim before publication.",
            consensus_confidence=0.72,
            disagreement_confirmation="The reviewers agree that evidence is missing.",
            debate_metadata=DebateMetadata(
                task_type=TaskType.CODE_REVIEW,
                provider_mode=ProviderMode.STABLE,
                quorum_achieved=True,
                termination_reason=TerminationReason.COMPLETED,
            ),
        )
        return judgment, _make_call_result()

    with patch.object(engine.provider, "call", side_effect=respond) as provider_call:
        result = await engine.critique(_make_config())

    assert isinstance(result, ConsensusSchema)
    # A model_copy(update=...) can bypass validation even on a typed response.
    ConsensusSchema.model_validate(result.model_dump())
    calls = provider_call.await_args_list
    assert provider_call.call_count == len(calls)
    assert sorted(call.kwargs["role_type"] for call in calls[:3]) == sorted(replies)
    assert all(call.kwargs["response_model"] is CritiqueSchema for call in calls[:3])
    if len(calls) == 3:
        return result, None

    assert len(calls) == 4
    judge = calls[3].kwargs
    assert judge["role_type"] == "judge"
    assert judge["response_model"] is ConsensusSchema
    return result, judge["messages"][0]["content"]


class TestQuickCritiqueEngine:
    """Tests for the single-round critique engine."""

    @pytest.mark.asyncio
    async def test_all_roles_succeed(self) -> None:
        result, summary = await _run_review(
            critic_a=(_make_valid_critique("ROLE_A"), _make_call_result()),
            critic_b=(_make_valid_critique("ROLE_B"), _make_call_result()),
            devil_advocate=(_make_valid_critique("DA_ROLE", is_da=True), _make_call_result()),
        )

        assert summary is not None
        assert "Qualifying review calls: 3/3" in summary
        assert result.debate_metadata.termination_reason is TerminationReason.COMPLETED
        assert result.debate_metadata.quorum_achieved is True
        assert result.partial_return is False
        assert result.final_conclusion == "Revise the causal claim before publication."
        assert [item.role_id for item in result.critiques_summary] == [
            "Critic Alpha",
            "Critic Beta",
            "Critic Gamma",
        ]

    @pytest.mark.asyncio
    async def test_one_role_failing_quorum_met(self) -> None:
        """Two distinct opinions survive one failed reviewer and reach the judge."""
        critic = _make_valid_critique("ROLE_B")
        advocate = _make_valid_critique("DA_ROLE", is_da=True).model_copy(update={"evidence": "The comparison omits the untreated group."})
        result, summary = await _run_review(
            critic_a=(None, _make_call_result("ROLE_FAILED")),
            critic_b=(critic, _make_call_result()),
            devil_advocate=(advocate, _make_call_result()),
        )

        assert summary is not None
        assert "Qualifying review calls: 2/3" in summary
        assert "Calls outside quorum: 1" in summary
        assert critic.evidence in summary
        assert advocate.evidence in summary
        assert "ROLE_B" not in summary and "DA_ROLE" not in summary
        assert result.debate_metadata.termination_reason is TerminationReason.COMPLETED
        assert result.debate_metadata.quorum_achieved is True
        assert result.partial_return is False
        assert result.final_conclusion == "Revise the causal claim before publication."
        assert result.consensus_confidence == 0.72
        assert result.critiques_summary == [
            critic.model_copy(update={"role_id": "Critic Alpha"}),
            advocate.model_copy(update={"role_id": "Critic Beta"}),
        ]

    @pytest.mark.asyncio
    async def test_two_roles_failing_partial_return(self) -> None:
        """Only the second reviewer responds. No judge should run."""
        critic = _make_valid_critique("ROLE_B")
        result, summary = await _run_review(
            critic_a=(None, _make_call_result("ROLE_FAILED")),
            critic_b=(critic, _make_call_result()),
            devil_advocate=(None, _make_call_result("ROLE_FAILED")),
        )

        assert summary is None
        assert result.debate_metadata.termination_reason is TerminationReason.QUORUM_FAILED
        assert result.debate_metadata.quorum_achieved is False
        assert result.partial_return is True
        assert result.consensus_confidence == 0.0
        assert result.critiques_summary == [critic.model_copy(update={"role_id": "Critic Alpha"})]

    @pytest.mark.asyncio
    async def test_parse_failure_counts_without_adding_a_structured_opinion(self) -> None:
        """Change only the third status. Two calls count but only one supplies a critique."""
        critic = _make_valid_critique("ROLE_B")
        result, summary = await _run_review(
            critic_a=(None, _make_call_result("ROLE_FAILED")),
            critic_b=(critic, _make_call_result()),
            devil_advocate=(None, _make_call_result("PARSE_FAILED")),
        )

        assert summary is not None
        assert "Qualifying review calls: 2/3" in summary
        assert critic.evidence in summary
        assert "Critic Beta" not in summary
        assert result.critiques_summary == [critic.model_copy(update={"role_id": "Critic Alpha"})]

    @pytest.mark.asyncio
    async def test_judge_failure_preserves_two_opinions(self) -> None:
        critic = _make_valid_critique("ROLE_B")
        advocate = _make_valid_critique("DA_ROLE", is_da=True).model_copy(update={"evidence": "The comparison omits the untreated group."})
        result, summary = await _run_review(
            critic_a=(None, _make_call_result("ROLE_FAILED")),
            critic_b=(critic, _make_call_result()),
            devil_advocate=(advocate, _make_call_result()),
            judge_fails=True,
        )

        assert summary is not None
        assert "Quorum met: True" in summary
        assert critic.evidence in summary and advocate.evidence in summary
        assert result.debate_metadata.termination_reason is TerminationReason.JUDGE_FAILED
        assert result.partial_return is True
        assert result.consensus_confidence == 0.0
        assert result.critiques_summary == [
            critic.model_copy(update={"role_id": "Critic Alpha"}),
            advocate.model_copy(update={"role_id": "Critic Beta"}),
        ]

    @pytest.mark.asyncio
    async def test_cost_budget_exceeded_before_reviews(self) -> None:
        config = _make_config(cost_budget_usd=0.001)
        engine = QuickCritiqueEngine(ProviderConfig(timeout_seconds=10.0))
        engine.provider._cost_accumulated = 0.002

        with patch.object(engine.provider, "call") as provider_call:
            result = await engine.critique(config)

        provider_call.assert_not_called()
        assert isinstance(result, ConsensusSchema)
        assert result.debate_metadata.termination_reason is TerminationReason.COST_BUDGET_EXCEEDED
        assert result.partial_return is False
        assert result.critiques_summary == []
        assert "cost budget exceeded" in result.final_conclusion.lower()


# ===================================================================
# Anonymization tests
# ===================================================================


class TestAnonymization:
    """Test that anonymization removes role identity from critiques."""

    def test_anonymize_replaces_role_ids(self) -> None:
        critiques = [
            _make_valid_critique(role_id="ROLE_A"),
            _make_valid_critique(role_id="ROLE_B"),
            _make_valid_critique(role_id="DA_ROLE"),
        ]

        anonymized = anonymize_critiques(critiques)

        assert anonymized[0].role_id == "Critic Alpha"
        assert anonymized[1].role_id == "Critic Beta"
        assert anonymized[2].role_id == "Critic Gamma"

    def test_anonymize_preserves_devil_advocate_flag(self) -> None:
        critiques = [
            _make_valid_critique(role_id="ROLE_A"),
            _make_valid_critique(role_id="DA_ROLE", is_da=True),
        ]

        anonymized = anonymize_critiques(critiques)

        assert anonymized[0].is_devil_advocate is False
        assert anonymized[1].is_devil_advocate is True

    def test_anonymize_does_not_mutate_original(self) -> None:
        critiques = [_make_valid_critique(role_id="ROLE_A")]
        anonymized = anonymize_critiques(critiques)

        assert critiques[0].role_id == "ROLE_A"
        assert anonymized[0].role_id == "Critic Alpha"

    def test_anonymize_beyond_three_roles(self) -> None:
        critiques = [_make_valid_critique(role_id=f"ROLE_{i}") for i in range(5)]
        anonymized = anonymize_critiques(critiques)

        assert anonymized[0].role_id == "Critic Alpha"
        assert anonymized[1].role_id == "Critic Beta"
        assert anonymized[2].role_id == "Critic Gamma"
        assert anonymized[3].role_id == "Critic 4"
        assert anonymized[4].role_id == "Critic 5"


# ===================================================================
# Judge summary tests
# ===================================================================


class TestJudgeSummary:
    """Test that the judge receives a structured summary of critiques."""

    @pytest.mark.asyncio
    async def test_judge_receives_prefixes_but_caller_keeps_full_text(self) -> None:
        evidence = "e" * 199 + "X" + " evidence tail"
        fix = "f" * 149 + "Y" + " fix tail"
        advocate = _make_valid_critique("DA_ROLE", is_da=True).model_copy(update={"evidence": evidence, "suggested_fix": fix})
        result, summary = await _run_review(
            critic_a=(None, _make_call_result("ROLE_FAILED")),
            critic_b=(_make_valid_critique("ROLE_B"), _make_call_result()),
            devil_advocate=(advocate, _make_call_result()),
        )

        assert summary is not None
        # The advocate's evidence appears in both the general and advocate sections.
        assert summary.count(evidence[:200] + "\n") == 2
        assert fix[:150] + "\n" in summary
        assert "evidence tail" not in summary and "fix tail" not in summary
        returned = result.critiques_summary[1]
        assert returned.evidence == evidence
        assert returned.suggested_fix == fix

    def test_judge_summary_contains_critique_info(self) -> None:
        critiques = [
            _make_valid_critique(role_id="ROLE_A", severity=Severity.CRITICAL),
            _make_valid_critique(role_id="ROLE_B", severity=Severity.MINOR),
        ]

        summary = build_judge_summary(critiques, (True, 2))

        assert "CRITICAL" in summary
        assert "MINOR" in summary
        assert "Quorum met: True" in summary
        assert "Qualifying review calls: 2/3" in summary

    def test_judge_summary_with_failed_reviewers(self) -> None:
        critiques = [_make_valid_critique(role_id="ROLE_A")]
        summary = build_judge_summary(critiques, (False, 1))

        assert "Quorum met: False" in summary
        assert "Qualifying review calls: 1/3" in summary
        assert "Calls outside quorum: 2" in summary

    def test_judge_summary_groups_by_severity(self) -> None:
        critiques = [
            _make_valid_critique(role_id="ROLE_A", severity=Severity.MINOR),
            _make_valid_critique(role_id="ROLE_B", severity=Severity.CRITICAL),
            _make_valid_critique(role_id="ROLE_C", severity=Severity.MAJOR),
        ]

        summary = build_judge_summary(critiques, (True, 3))

        assert summary.index("### CRITICAL") < summary.index("### MAJOR") < summary.index("### MINOR")


# ===================================================================
# Quorum check tests
# ===================================================================


class TestQuorumCheck:
    """Test quorum check logic."""

    def test_all_success_quorum_met(self) -> None:
        results = [
            _make_call_result("SUCCESS"),
            _make_call_result("SUCCESS"),
            _make_call_result("SUCCESS"),
        ]
        quorum_met, count = check_quorum(results)
        assert quorum_met is True
        assert count == 3

    def test_two_success_quorum_met(self) -> None:
        results = [
            _make_call_result("SUCCESS"),
            _make_call_result("ROLE_FAILED"),
            _make_call_result("SUCCESS"),
        ]
        quorum_met, count = check_quorum(results)
        assert quorum_met is True
        assert count == 2

    def test_one_success_quorum_not_met(self) -> None:
        results = [
            _make_call_result("SUCCESS"),
            _make_call_result("ROLE_FAILED"),
            _make_call_result("ROLE_FAILED"),
        ]
        quorum_met, count = check_quorum(results)
        assert quorum_met is False
        assert count == 1

    def test_parse_failed_counts_as_success(self) -> None:
        results = [
            _make_call_result("PARSE_FAILED"),
            _make_call_result("SUCCESS"),
            _make_call_result("ROLE_FAILED"),
        ]
        quorum_met, count = check_quorum(results)
        assert quorum_met is True
        assert count == 2


# ===================================================================
# DebateOrchestrator tests
# ===================================================================


class TestDebateOrchestrator:
    """Tests for the multi-round async debate orchestrator."""

    @pytest.fixture
    def orchestrator(self) -> DebateOrchestrator:
        """Job lifecycle tests use an empty store without a Redis connection."""
        with patch("debate_engine.orchestration.debate.RedisStorage", autospec=True) as storage:
            storage.return_value.list_jobs.return_value = []
            return DebateOrchestrator(ProviderConfig())

    @pytest.mark.asyncio
    async def test_submit_returns_job_id(self, orchestrator: DebateOrchestrator) -> None:
        config = DebateConfigSchema(
            content="Test debate query.",
            max_rounds=1,
        )

        # Mock the background task
        with patch.object(orchestrator, "_run_debate", new_callable=AsyncMock):
            job_id = await orchestrator.submit(config)

        assert isinstance(job_id, str)
        assert len(job_id) > 0

        job = await orchestrator.get_status(job_id)
        assert job.status == JobStatus.PENDING

    @pytest.mark.asyncio
    async def test_get_nonexistent_job_raises(self, orchestrator: DebateOrchestrator) -> None:
        with pytest.raises(KeyError, match="not found"):
            await orchestrator.get_status("nonexistent_id")

    @pytest.mark.asyncio
    async def test_cancel_pending_job(self, orchestrator: DebateOrchestrator) -> None:
        config = DebateConfigSchema(
            content="Test debate content.",
            max_rounds=1,
        )

        with patch.object(orchestrator, "_run_debate", new_callable=AsyncMock):
            job_id = await orchestrator.submit(config)

        cancelled = await orchestrator.cancel(job_id)
        assert cancelled is True

        job = await orchestrator.get_status(job_id)
        assert job.status == JobStatus.CANCELLED

    @pytest.mark.asyncio
    async def test_cancel_nonexistent_job_raises(self, orchestrator: DebateOrchestrator) -> None:
        with pytest.raises(KeyError, match="not found"):
            await orchestrator.cancel("nonexistent_id")

    @pytest.mark.asyncio
    async def test_cancel_completed_job_returns_false(self, orchestrator: DebateOrchestrator) -> None:
        config = DebateConfigSchema(
            content="Test debate content.",
            max_rounds=1,
        )

        with patch.object(orchestrator, "_run_debate", new_callable=AsyncMock):
            job_id = await orchestrator.submit(config)

        # Manually set to DONE
        orchestrator._task_store[job_id].status = "DONE"

        cancelled = await orchestrator.cancel(job_id)
        assert cancelled is False


# ===================================================================
# Utility tests
# ===================================================================


class TestUtilities:
    """Test utility functions."""

    def test_generate_request_id_is_unique(self) -> None:
        id1 = generate_request_id()
        id2 = generate_request_id()
        assert id1 != id2
        assert len(id1) == 36  # UUID format

    def test_generate_request_id_is_valid_uuid(self) -> None:
        import uuid

        request_id = generate_request_id()
        # Should not raise
        uuid.UUID(request_id)

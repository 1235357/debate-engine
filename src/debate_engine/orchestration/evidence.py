"""Shared rules for the final review round in both orchestration paths."""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any

from ..providers.llm_provider import CallResult
from ..schemas import (
    ConsensusSchema,
    CritiqueSchema,
    DebateMetadata,
    ProviderMode,
    TaskType,
    TerminationReason,
)


def collect_reviews(
    roles: Sequence[str], results: Sequence[tuple[Any, CallResult] | BaseException]
) -> tuple[list[CritiqueSchema], list[CallResult]]:
    """Keep every call for accounting. Only structured reviews carry evidence."""
    critiques: list[CritiqueSchema] = []
    calls: list[CallResult] = []
    for role, result in zip(roles, results, strict=True):
        if isinstance(result, BaseException):
            calls.append(CallResult(status="ROLE_FAILED", model_used="unknown", error_message=str(result)))
            continue
        item, call = result
        calls.append(call)
        # The provider returns raw text on parse failure, including the empty string.
        if call.status == "SUCCESS" and isinstance(item, CritiqueSchema):
            critiques.append(item.model_copy(update={"role_id": role, "is_devil_advocate": role == "DA_ROLE", "raw_response": None}))
    return critiques, calls


def stop_before_judge(*, budget_exhausted: bool, qualifying_reviews: int, readable_critiques: int) -> TerminationReason | None:
    """A counted response can be malformed. The judge needs at least one review."""
    if budget_exhausted:
        return TerminationReason.COST_BUDGET_EXCEEDED
    if qualifying_reviews < 2:
        return TerminationReason.QUORUM_FAILED
    if not readable_critiques:
        return TerminationReason.NO_READABLE_CRITIQUES
    return None


def finish_review(
    *,
    request_id: str,
    job_id: str | None,
    task_type: TaskType,
    provider_mode: ProviderMode,
    start_time: float,
    rounds: int,
    total_cost: float,
    models_used: set[str],
    parse_attempts: int,
    qualifying_reviews: int,
    anonymous_reviews: list[CritiqueSchema],
    reason: TerminationReason | None,
    judgment: ConsensusSchema | None,
) -> ConsensusSchema:
    """Attach observed counts and anonymous evidence, even on an early return."""
    if reason is None and not isinstance(judgment, ConsensusSchema):
        reason = TerminationReason.JUDGE_FAILED
    metadata = DebateMetadata(
        request_id=request_id,
        job_id=job_id,
        task_type=task_type,
        provider_mode=provider_mode,
        rounds_completed=rounds,
        total_cost_usd=round(total_cost, 6),
        total_latency_ms=round((time.monotonic() - start_time) * 1000, 1),
        models_used=sorted(models_used),
        # Existing clients use this flag for a delivered judgment. The two
        # counts below survive a judge failure and describe the review stage.
        quorum_achieved=reason is None,
        qualifying_reviews=qualifying_reviews,
        readable_critiques=len(anonymous_reviews),
        termination_reason=reason or TerminationReason.COMPLETED,
        parse_attempts_total=parse_attempts,
    )
    if reason is None:
        assert isinstance(judgment, ConsensusSchema)
        return ConsensusSchema.model_validate(
            {
                **judgment.model_dump(),
                "debate_metadata": metadata,
                "critiques_summary": anonymous_reviews,
                "partial_return": False,
            }
        )

    explanations = {
        TerminationReason.COST_BUDGET_EXCEEDED: "Cost budget exceeded before a judgment was available.",
        TerminationReason.QUORUM_FAILED: "Fewer than two review calls counted toward quorum.",
        TerminationReason.NO_READABLE_CRITIQUES: "The calls met quorum but produced no structured critique.",
        TerminationReason.JUDGE_FAILED: "The judge returned no usable decision.",
    }
    return ConsensusSchema(
        final_conclusion=explanations[reason],
        consensus_confidence=0.0,
        disagreement_confirmation="No consensus was reached. Review the available evidence separately.",
        partial_return=bool(anonymous_reviews),
        critiques_summary=anonymous_reviews,
        debate_metadata=metadata,
    )

"""QuickCritiqueEngine -- the v0.1 synchronous critique pipeline.

Executes a single round of multi-role structured critique:
  Phase 0: Route task type, load role templates
  Phase 1: Concurrent critique generation (asyncio.gather, 3 roles)
  Phase 2: Anonymize critiques
  Phase 3: Quorum check
  Phase 4: Judge summarization (quorum and at least one readable critique)
  Phase 5: Format result, log, return ConsensusSchema
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from ..api.key_manager import APIKeyManager
from ..providers.config import ProviderConfig
from ..providers.llm_provider import CallResult, LLMProvider
from .base import (
    anonymize_critiques,
    build_judge_summary,
    build_role_system_prompt,
    check_quorum,
    generate_request_id,
)
from .evidence import collect_reviews, finish_review, stop_before_judge
from .role_templates import JUDGE_SYSTEM_PROMPT

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Task type auto-detection (keyword matching)
# ---------------------------------------------------------------------------

_TASK_TYPE_KEYWORDS: dict[str, list[str]] = {
    "CODE_REVIEW": [
        "function",
        "class ",
        "def ",
        "import ",
        "code",
        "bug",
        "sql",
        "query",
        "api",
        "endpoint",
        "repository",
        "module",
        "refactor",
        "test",
        "pytest",
        "unittest",
        "async def",
    ],
    "RAG_VALIDATION": [
        "context",
        "retrieval",
        "document",
        "source",
        "reference",
        "hallucin",
        "grounding",
        "rag",
        "embedding",
        "vector",
        "chunk",
        "passage",
        "citation",
    ],
    "ARCHITECTURE_DECISION": [
        "architect",
        "microservice",
        "monolith",
        "scalab",
        "design pattern",
        "infrastructure",
        "deploy",
        "kubernetes",
        "docker",
        "event-driven",
        "cqrs",
        "event sourcing",
        "service mesh",
        "load balanc",
    ],
}


def _auto_detect_task_type(content: str) -> str:
    """Simple keyword-based task type detection.

    Returns the task type string with the highest keyword hit count, or
    ``"GENERAL_CRITIQUE"`` if no type scores above the threshold.
    """
    content_lower = content.lower()
    scores: dict[str, int] = {}
    for task_type, keywords in _TASK_TYPE_KEYWORDS.items():
        scores[task_type] = sum(1 for kw in keywords if kw in content_lower)
    best_type = max(scores, key=scores.get)  # type: ignore[arg-type]
    if scores[best_type] < 2:
        return "GENERAL_CRITIQUE"
    return best_type


def _resolve_task_type(raw: Any) -> str:
    """Normalize task_type to a plain string regardless of input type.

    Handles both ``TaskType`` enum members and raw strings.
    """
    if hasattr(raw, "value"):
        return str(raw.value)
    return str(raw)


def _resolve_provider_mode(config: ProviderConfig) -> str:
    """Return the provider mode as a string matching the schema enum."""
    return config.mode.value


# ---------------------------------------------------------------------------
# QuickCritiqueEngine
# ---------------------------------------------------------------------------


class QuickCritiqueEngine:
    """v0.1 synchronous (async-capable) critique engine.

    Executes a single round of multi-role structured critique and returns a
    :class:`ConsensusSchema` (imported from ``debate_engine.schemas``).

    Parameters
    ----------
    provider_config:
        Provider configuration.  When ``None``, :meth:`ProviderConfig.from_env`
        is used to read settings from environment variables.
    """

    def __init__(
        self,
        provider_config: ProviderConfig | None = None,
        key_manager: APIKeyManager | None = None,
    ) -> None:
        self.provider = LLMProvider(provider_config or ProviderConfig.from_env(), key_manager=key_manager)

    async def critique(self, config: Any) -> Any:
        """Run the full quick_critique pipeline.

        Parameters
        ----------
        config:
            A ``CritiqueConfigSchema`` instance from ``debate_engine.schemas``.

        Returns
        -------
        ConsensusSchema
            Inspect the termination reason. A stopped run with usable critiques
            sets ``partial_return=True``. A stop with no critiques leaves it false.
        """
        # Lazy import to avoid hard dependency at module level
        from debate_engine.schemas import (
            ConsensusSchema,
            CritiqueSchema,
        )
        from debate_engine.schemas import (
            ProviderMode as SchemaProviderMode,
        )
        from debate_engine.schemas import (
            TaskType as SchemaTaskType,
        )

        request_id = generate_request_id()
        start_time = time.monotonic()
        logger.info("quick_critique started request_id=%s", request_id)

        # ------------------------------------------------------------------
        # Phase 0: Route task type, load role templates
        # ------------------------------------------------------------------
        raw_task_type = config.task_type
        task_type_str = _resolve_task_type(raw_task_type)

        if task_type_str == "AUTO":
            task_type_str = _auto_detect_task_type(config.content)
            logger.info("Auto-detected task_type=%s", task_type_str)

        # Map to schema enum
        try:
            task_type_enum = SchemaTaskType(task_type_str)
        except ValueError:
            task_type_enum = SchemaTaskType.GENERAL_CRITIQUE

        provider_mode_str = _resolve_provider_mode(self.provider.config)
        try:
            provider_mode_enum = SchemaProviderMode(provider_mode_str)
        except ValueError:
            provider_mode_enum = SchemaProviderMode.STABLE

        enable_da = getattr(config, "enable_devil_advocate", True)
        cost_budget = getattr(config, "cost_budget_usd", 0.30)
        custom_prompts = getattr(config, "custom_role_prompts", None) or {}

        roles = ["ROLE_A", "ROLE_B", "DA_ROLE"] if enable_da else ["ROLE_A", "ROLE_B", "ROLE_C"]
        role_types = ["critic_a", "critic_b", "devil_advocate"] if enable_da else ["critic_a", "critic_b", "critic_c"]

        # ------------------------------------------------------------------
        # Phase 1: Concurrent critique generation
        # ------------------------------------------------------------------
        async def _run_role(role: str, role_type: str) -> tuple[Any, CallResult]:
            system_prompt = build_role_system_prompt(
                role_type=role,
                task_type=task_type_str,
                custom_prompt=custom_prompts.get(role),
            )
            user_message = {
                "role": "user",
                "content": (
                    f"Please critique the following content. Output a valid "
                    f"JSON object matching the CritiqueSchema.\n\n"
                    f"--- Content to critique ---\n{config.content}\n"
                    f"--- End of content ---"
                ),
            }
            return await self.provider.call(
                messages=[user_message],
                system_prompt=system_prompt,
                response_model=CritiqueSchema,
                role_type=role_type,
                temperature=0.3,
            )

        results = []
        if self.provider.cost_accumulated < cost_budget:
            results = await asyncio.gather(
                *[_run_role(role, kind) for role, kind in zip(roles, role_types, strict=True)],
                return_exceptions=True,
            )
        reviews, calls = collect_reviews(roles if results else [], results)
        anonymous = anonymize_critiques(reviews)
        quorum = check_quorum(calls)
        qualified = quorum[1]
        stop = stop_before_judge(
            budget_exhausted=self.provider.cost_accumulated >= cost_budget,
            qualifying_reviews=qualified,
            readable_critiques=len(anonymous),
        )
        judgment = None
        if stop is None:
            parsed, judge_call = await self.provider.call(
                messages=[{"role": "user", "content": build_judge_summary(anonymous, quorum)}],
                system_prompt=JUDGE_SYSTEM_PROMPT,
                response_model=ConsensusSchema,
                role_type="judge",
                temperature=0.2,
            )
            calls.append(judge_call)
            if judge_call.status == "SUCCESS":
                judgment = parsed

        result = finish_review(
            request_id=request_id,
            job_id=None,
            task_type=task_type_enum,
            provider_mode=provider_mode_enum,
            start_time=start_time,
            rounds=1,
            total_cost=self.provider.cost_accumulated,
            models_used={call.model_used for call in calls if call.model_used and call.model_used != "unknown"},
            parse_attempts=sum(call.parse_attempts for call in calls),
            qualifying_reviews=qualified,
            anonymous_reviews=anonymous,
            reason=stop,
            judgment=judgment,
        )
        logger.info(
            "quick_critique request_id=%s cost=%.6f qualifying=%d readable=%d termination=%s",
            request_id,
            self.provider.cost_accumulated,
            qualified,
            len(anonymous),
            result.debate_metadata.termination_reason.value,
        )
        return result

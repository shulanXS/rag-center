"""The one evidence builder of the kernel.

Two components used to build evidence, and they did it twice:

* :class:`~app.services.evidence_orchestration_service.EvidenceOrchestrationService`
  — the *retrieve* path's optional LLM evidence orchestration, and
* :class:`~app.services.research_decider_service.ResearchDeciderService`
  plus :class:`~app.services.research_finalizer_service.ResearchFinalizerService`
  — the *Research* path's "LLM picks evidence → build a pack".

Both do the same two things:

1. **select** — ask a model which candidates support which aspects,
2. **build** — turn the selection into an :class:`EvidencePack`, with
   the tenant / knowledge base / index version validation that makes
   the pack trustworthy.

This module has exactly one implementation of each:

:class:`EvidenceSelector`
    the LLM selection. It carries the *prompt* and the *output
    validation* of the three flows; the flows differ only in what they
    ask for (aspects → evidence, evidence → answers, or both).

:class:`EvidenceBuilder`
    the pack construction. It re-reads the selected chunks from the
    repository, so a pack can never contain a chunk the tenant may not
    see. It is the only component that constructs an
    :class:`EvidencePack`.

The retrieve path calls the builder with a **single aspect** — the
whole question — and the Research path calls it with the planner's
aspects. The product of both is the same schema, so the frontend does
not have to know which path produced the pack.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from app.core.logging import get_logger
from app.repositories.chunk_repository import ChunkRepository
from app.schemas.rag import (
    EvidenceGroup,
    EvidenceGroupItem,
    EvidenceItem,
    EvidencePack,
    EvidenceRole,
    EvidenceStatus,
)

logger = get_logger(__name__)

DEFAULT_MAX_OUTPUT_CHARS = 12000

#: The prompt of the *retrieve* path's evidence orchestration: the LLM
#: does not answer the question, it only picks the evidence.
EVIDENCE_ORCHESTRATION_PROMPT = """你是 RAG 证据编排器，不负责回答问题。

任务：
1. 将用户问题拆成回答时必须覆盖的最少要点。
2. 只从给定 candidates 中选择能够支撑这些要点的证据。
3. core 表示直接回答要点，supporting 表示提供必要条件、范围或补充说明。
4. 不要因为主题相似就选择候选，不要选择重复证据。
5. 每个必要要点都必须输出；没有核心证据时返回空 evidence 数组。
6. 同一候选可以支撑多个要点。
7. 不生成答案，不改写证据，不输出候选中不存在的事实。

严格返回 JSON：
{"aspects":[{"aspect":"简短的问题要点","evidence":[{"index":0,"role":"core|supporting"}]}]}
"""

#: How many candidates the selector may choose from.
MAX_EVIDENCE_CANDIDATES = 20
#: How many of them are reserved for the *rest* of the pool, so that a
#: reranked head can never starve the pool of alternatives.
MIN_BASE_POOL_CANDIDATES = 6
#: The default number of evidence items a pack may contain.
DEFAULT_MAX_EVIDENCE_ITEMS = 8
#: How many characters of one candidate the model may see.
MAX_EVIDENCE_TEXT_CHARS = 2048
#: The maximum length of one aspect description.
MAX_ASPECT_CHARS = 100


def prompt_sha256() -> str:
    """The fingerprint of the evidence orchestration prompt.

    The offline comparison script records it next to every run, so a
    result can be traced to the exact prompt that produced it.
    """
    import hashlib

    return hashlib.sha256(EVIDENCE_ORCHESTRATION_PROMPT.encode("utf-8")).hexdigest()


class InvalidEvidenceOutput(ValueError):
    """The model returned something that is not a valid selection.

    A dedicated type — rather than a bare ``ValueError`` — because the
    failure means something specific: the *model's answer* was
    malformed, not that the code was called wrongly. The flows that
    catch it degrade the evidence; they must not confuse it with a
    programming error.
    """


class EvidenceAspectLike(Protocol):
    """The part of an aspect the pack builder needs.

    Both the kernel's :class:`~app.core.rag.models.AspectSpec` and the
    outward ``ResearchAspect`` satisfy it, so the builder does not
    depend on the outward schema.
    """

    aspect_id: str
    description: str


class EvidenceCandidateLike(Protocol):
    """The part of a candidate the pack builder needs."""

    chunk_id: str
    source: str
    best_rank: int | None
    rounds: list[int]
    query_ids: list[str]


@dataclass(frozen=True, slots=True)
class EvidenceReference:
    """A candidate the model selected, and the role it plays."""

    candidate_index: int
    role: EvidenceRole


@dataclass(slots=True)
class EvidencePackBuildResult:
    pack: EvidencePack
    evidence_id_by_candidate_index: dict[int, str]
    budget_exceeded: bool = False


def recompute_evidence_status(
    *,
    aspects: list[EvidenceAspectLike],
    groups: list[EvidenceGroup],
) -> tuple[EvidenceStatus, list[str]]:
    covered_by_name = {group.aspect: group.covered for group in groups}
    missing_aspects = [
        aspect.description
        for aspect in aspects
        if not covered_by_name.get(aspect.description, False)
    ]
    covered_count = len(aspects) - len(missing_aspects)
    if aspects and covered_count == len(aspects):
        return "complete", []
    if covered_count == 0:
        return "missing", missing_aspects
    return "partial", missing_aspects


class EvidenceBuilder:
    """Builds an evidence pack after repository-backed validation.

    The builder is the **only** component that constructs an
    :class:`EvidencePack`. It re-reads the selected chunks from the
    repository, so a pack can only contain a chunk that is visible to
    the tenant, in the knowledge base and in the index version the run
    was scoped to.
    """

    def __init__(self, chunk_repository: ChunkRepository) -> None:
        self.chunk_repository = chunk_repository

    async def build(
        self,
        *,
        tenant_id: str,
        index_versions: dict[str, str],
        aspects: list[EvidenceAspectLike],
        selections: dict[str, list[EvidenceReference]],
        candidates: list[EvidenceCandidateLike],
        evidence_order: list[int] | None = None,
        max_items: int | None = None,
        max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
    ) -> EvidencePackBuildResult:
        selected_indexes = self._selected_indexes(
            aspects=aspects,
            selections=selections,
            evidence_order=evidence_order,
        )
        if max_items is not None:
            selected_indexes = selected_indexes[:max_items]
        selected_ids = [candidates[index].chunk_id for index in selected_indexes]
        if any(not chunk_id for chunk_id in selected_ids):
            raise PermissionError("selected evidence has no repository chunk id")
        unique_ids = list(dict.fromkeys(selected_ids))
        chunks = await self.chunk_repository.get_by_ids_in_versioned_scope(
            unique_ids,
            tenant_id=tenant_id,
            index_versions=index_versions,
        )
        by_id = {chunk.id: chunk for chunk in chunks}
        if len(by_id) != len(unique_ids) or any(chunk_id not in by_id for chunk_id in unique_ids):
            raise PermissionError("selected evidence failed tenant, kb, or index validation")

        evidence_id_by_index: dict[int, str] = {}
        items: list[EvidenceItem] = []
        output_chars = 0
        budget_exceeded = False
        for index in selected_indexes:
            candidate = candidates[index]
            chunk = by_id[candidate.chunk_id]
            content = chunk.content
            if output_chars + len(content) > max_output_chars:
                budget_exceeded = True
                continue
            evidence_id = f"E{len(items) + 1}"
            evidence_id_by_index[index] = evidence_id
            items.append(
                EvidenceItem(
                    evidence_id=evidence_id,
                    chunk_id=chunk.id,
                    kb_id=chunk.kb_id,
                    document_id=chunk.document_id,
                    title=chunk.title,
                    heading_path=self._heading_path(chunk.metadata_ or {}),
                    index_version=chunk.index_version,
                    content=content,
                    source=candidate.source,
                    retrieved_rank=candidate.best_rank,
                    rounds=list(candidate.rounds),
                    query_ids=list(candidate.query_ids),
                )
            )
            output_chars += len(content)

        groups: list[EvidenceGroup] = []
        for aspect in aspects:
            references = [
                EvidenceGroupItem(
                    evidence_id=evidence_id_by_index[reference.candidate_index],
                    role=reference.role,
                )
                for reference in selections.get(aspect.aspect_id, [])
                if reference.candidate_index in evidence_id_by_index
            ]
            groups.append(
                EvidenceGroup(
                    aspect=aspect.description,
                    evidence=references,
                    covered=any(reference.role == "core" for reference in references),
                )
            )

        status, missing_aspects = recompute_evidence_status(aspects=aspects, groups=groups)
        return EvidencePackBuildResult(
            pack=EvidencePack(
                status=status,
                missing_aspects=missing_aspects,
                groups=groups,
                items=items,
            ),
            evidence_id_by_candidate_index=evidence_id_by_index,
            budget_exceeded=budget_exceeded,
        )

    @staticmethod
    def _selected_indexes(
        *,
        aspects: list[EvidenceAspectLike],
        selections: dict[str, list[EvidenceReference]],
        evidence_order: list[int] | None,
    ) -> list[int]:
        ordered: list[int] = []
        seen: set[int] = set()
        for index in evidence_order or []:
            if index not in seen:
                ordered.append(index)
                seen.add(index)
        for aspect in aspects:
            for reference in selections.get(aspect.aspect_id, []):
                if reference.candidate_index not in seen:
                    ordered.append(reference.candidate_index)
                    seen.add(reference.candidate_index)
        return ordered

    @staticmethod
    def _heading_path(metadata: dict) -> str | None:
        value = metadata.get("heading_path")
        if isinstance(value, list):
            return "/".join(str(item) for item in value if str(item).strip()) or None
        if value is None:
            return None
        return str(value).strip() or None


@dataclass(slots=True)
class SelectionResult:
    """What a selection produced.

    ``selections`` maps an aspect id to the candidates the model chose
    for it; ``next_queries`` and ``resolved_values`` are the extra
    outputs the Research flow asks for. The retrieve flow leaves them
    empty — the same component serves both.
    """

    selections: dict[str, list[EvidenceReference]] = field(default_factory=dict)
    next_queries: list[Any] = field(default_factory=list)
    resolved_values: list[Any] = field(default_factory=list)
    missing_aspect_ids: list[str] = field(default_factory=list)
    raw_output: dict | None = None
    answer_blocks: list[Any] = field(default_factory=list)


class EvidenceSelector:
    """The LLM selection of the evidence.

    The selector owns the *prompt* and the *validation* of the model's
    answer. The three flows that used to have their own copy of it now
    share this one:

    * the retrieve flow asks for "which candidate supports which
      aspect" and nothing else;
    * the Research decider asks the same thing **plus** the confirmed
      values and the supplement queries;
    * the Research finalizer asks for the same thing **plus** the
      answer blocks.

    A flow that does not need an extra output simply ignores it: the
    selector returns whatever the prompt asked for, and the caller
    reads the parts it cares about.
    """

    def __init__(
        self,
        *,
        prompt: str,
        provider: Any,
        timeout_seconds: float,
        max_tokens: int | None = None,
        thinking: str | None = None,
    ) -> None:
        self.prompt = prompt
        self.provider = provider
        self.timeout_seconds = timeout_seconds
        self.max_tokens = max_tokens
        self.thinking = thinking

    @property
    def model(self) -> str:
        return getattr(self.provider, "model", "")

    async def select(
        self,
        *,
        payload: dict,
        validator: Any,
    ) -> tuple[Any, dict]:
        """Run the model and validate its answer.

        ``validator`` receives the raw model output and returns the
        validated form. The selector does not know what a "validated
        form" is — the flow does.

        When the validation fails, the raw output is attached to the
        raised error (``raw_output``) and the error is re-raised
        **unchanged**, so the caller keeps the original exception type
        and message while still being able to report what the model
        actually answered.
        """
        kwargs: dict[str, Any] = {
            "system_prompt": self.prompt,
            "user_payload": payload,
            "temperature": 0.0,
            "timeout_seconds": self.timeout_seconds,
            "log_payload": False,
        }
        if self.max_tokens is not None:
            kwargs["max_tokens"] = self.max_tokens
        if self.thinking is not None:
            kwargs["thinking"] = self.thinking
        raw = await self.provider.chat_json(**kwargs)
        try:
            return validator(raw), raw
        except Exception as exc:
            # The raw answer is attached to the error so the caller can
            # still report what the model actually said. An error that
            # refuses the attribute (a frozen one, say) is not fatal:
            # the validation failure is the real problem.
            try:
                exc.raw_output = raw  # type: ignore[attr-defined]
            except (AttributeError, TypeError):
                logger.debug(
                    "EVIDENCE_SELECTOR_RAW_OUTPUT_UNAVAILABLE | error=%s",
                    type(exc).__name__,
                )
            raise

    def usage(self) -> dict:
        usage = getattr(self.provider, "last_usage", {})
        return dict(usage) if isinstance(usage, dict) else {}


__all__ = [
    "DEFAULT_MAX_EVIDENCE_ITEMS",
    "DEFAULT_MAX_OUTPUT_CHARS",
    "EVIDENCE_ORCHESTRATION_PROMPT",
    "MAX_ASPECT_CHARS",
    "MAX_EVIDENCE_CANDIDATES",
    "MAX_EVIDENCE_TEXT_CHARS",
    "MIN_BASE_POOL_CANDIDATES",
    "EvidenceAspectLike",
    "EvidenceBuilder",
    "EvidenceCandidateLike",
    "EvidencePackBuildResult",
    "EvidenceReference",
    "EvidenceSelector",
    "InvalidEvidenceOutput",
    "SelectionResult",
    "prompt_sha256",
    "recompute_evidence_status",
]

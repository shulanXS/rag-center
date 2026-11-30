"""The evidence orchestration of the retrieve path.

The service is a **thin adapter** over the kernel's
:class:`~app.core.rag.evidence.EvidenceBuilder` and
:class:`~app.core.rag.evidence.EvidenceSelector`:

* the **selector** owns the prompt and the validation of the model's
  answer — the same component the Research decider uses;
* the **builder** owns the construction of the pack — the same
  component the Research decider and finalizer use.

The retrieve path differs from the Research path in exactly one way:
it has **one aspect** (the whole question), where the Research path has
the planner's aspects. That is why the retrieve path does not need its
own copy of either half.
"""

from __future__ import annotations

from dataclasses import dataclass
from time import perf_counter
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.index_versions import DEFAULT_INDEX_VERSION
from app.core.logging import get_logger
from app.core.rag.candidate import Candidate
from app.core.rag.evidence import (
    DEFAULT_MAX_EVIDENCE_ITEMS,
    DEFAULT_MAX_OUTPUT_CHARS,
    EVIDENCE_ORCHESTRATION_PROMPT,
    MAX_ASPECT_CHARS,
    MAX_EVIDENCE_CANDIDATES,
    MAX_EVIDENCE_TEXT_CHARS,
    MIN_BASE_POOL_CANDIDATES,
    EvidenceBuilder,
    EvidenceReference,
    EvidenceSelector,
    InvalidEvidenceOutput,
    prompt_sha256,
)
from app.core.rag.models import AspectSpec
from app.providers.llm.base import LLMProvider
from app.providers.llm.openai_compatible import OpenAICompatibleLLMProvider
from app.repositories.chunk_repository import ChunkRepository
from app.schemas.rag import (
    EvidencePack,
    RetrieveEvidenceMetadata,
)

logger = get_logger(__name__)


@dataclass(slots=True)
class EvidenceOrchestrationResult:
    pack: EvidencePack | None
    metadata: RetrieveEvidenceMetadata


class EvidenceOrchestrationService:
    """Builds the optional evidence pack of the retrieve path.

    The service deliberately knows **nothing** about the Research
    schema: it works with the kernel's own
    :class:`~app.core.rag.models.AspectSpec` and with the kernel's
    :class:`~app.core.rag.candidate.Candidate`, so the retrieve
    path does not depend on the Research path.
    """

    def __init__(self, db: AsyncSession, llm_provider: LLMProvider | None = None) -> None:
        self.chunk_repository = ChunkRepository(db)
        self.llm_provider = llm_provider or OpenAICompatibleLLMProvider()
        self.selector = EvidenceSelector(
            prompt=EVIDENCE_ORCHESTRATION_PROMPT,
            provider=self.llm_provider,
            timeout_seconds=settings.evidence_timeout_seconds,
        )

    @property
    def builder(self) -> EvidenceBuilder:
        """The pack builder, bound to the current repository.

        The builder is created on demand so that it always uses the
        repository the service currently holds — the repository is
        swappable (a test may replace it), and a builder that captured
        an earlier one would read the wrong scope.
        """
        return EvidenceBuilder(self.chunk_repository)

    async def orchestrate(
        self,
        *,
        query: str,
        tenant_id: str,
        kb_ids: list[str],
        index_versions: dict[str, str],
        candidates: list[Candidate],
        retrieved_chunks: list[Candidate],
        enabled: bool,
        max_items: int | None = None,
        rerank_enabled: bool = False,
    ) -> EvidenceOrchestrationResult:
        metadata = RetrieveEvidenceMetadata(
            enabled=enabled,
            rerank_enabled=rerank_enabled,
        )
        if not enabled:
            return EvidenceOrchestrationResult(pack=None, metadata=metadata)

        started_at = perf_counter()
        try:
            evidence_candidates, context_included = self.build_candidates(
                candidates=candidates,
                retrieved_chunks=retrieved_chunks,
            )
            metadata.executed = True
            metadata.candidate_count = len(evidence_candidates)
            metadata.context_sources_included = context_included
            if not evidence_candidates:
                pack = EvidencePack(status="missing")
                metadata.status = pack.status
                return EvidenceOrchestrationResult(pack=pack, metadata=metadata)

            max_items = max_items or DEFAULT_MAX_EVIDENCE_ITEMS
            payload = {
                "question": query,
                "max_evidence_items": max_items,
                "candidates": [
                    {
                        "index": index,
                        "title": candidate.title,
                        "heading_path": candidate.heading_path,
                        "text": candidate.evidence_text()[:MAX_EVIDENCE_TEXT_CHARS],
                        "retrieved_rank": candidate.best_rank,
                        "source": candidate.source,
                    }
                    for index, candidate in enumerate(evidence_candidates)
                ],
            }
            (aspects, selected_indexes), _ = await self.selector.select(
                payload=payload,
                validator=lambda raw: self._validate_model_output(
                    raw,
                    candidate_count=len(evidence_candidates),
                    max_items=max_items,
                ),
            )
            specs = [
                AspectSpec(aspect_id=f"A{index + 1}", description=item["aspect"])
                for index, item in enumerate(aspects)
            ]
            selections = {
                specs[index].aspect_id: [
                    EvidenceReference(
                        candidate_index=reference["index"],
                        role=reference["role"],
                    )
                    for reference in item["evidence"]
                ]
                for index, item in enumerate(aspects)
            }
            build_result = await self.builder.build(
                tenant_id=tenant_id,
                index_versions={
                    kb_id: index_versions[kb_id] for kb_id in kb_ids if kb_id in index_versions
                },
                aspects=specs,
                selections=selections,
                candidates=evidence_candidates,
                evidence_order=selected_indexes,
                max_items=max_items,
                max_output_chars=DEFAULT_MAX_OUTPUT_CHARS,
            )
            pack = build_result.pack
            budget_exceeded = build_result.budget_exceeded
            metadata.evidence_count = len(pack.items)
            metadata.output_chars = sum(len(item.content) for item in pack.items)
            metadata.budget_exceeded = budget_exceeded
            metadata.status = pack.status
            return EvidenceOrchestrationResult(pack=pack, metadata=metadata)
        except Exception as exc:  # noqa: BLE001 - evidence is an optional, isolated enhancement
            metadata.degraded = True
            metadata.error = f"{type(exc).__name__}: {exc}"
            return EvidenceOrchestrationResult(pack=None, metadata=metadata)
        finally:
            metadata.latency_ms = int((perf_counter() - started_at) * 1000)

    @classmethod
    def build_candidates(
        cls,
        *,
        candidates: list[Candidate],
        retrieved_chunks: list[Candidate],
    ) -> tuple[list[Candidate], bool]:
        """The pool the selector may choose from.

        The pool is built from the **kernel's** candidates: the head of
        the ranked list plus their context sources, and the remaining
        candidates of the pass as the base pool. A base slot is always
        reserved so that a reranked head cannot starve the pool of the
        alternatives the model might still need.
        """
        top_and_context: list[Candidate] = []
        base_pool: list[Candidate] = []
        seen_ids: set[str] = set()
        seen_content: set[str] = set()
        context_included = False

        def add(target: list[Candidate], value: Candidate) -> bool:
            chunk_id = str(value.chunk_id or "")
            content = str(value.content or "").strip()
            normalized = " ".join(content.split()).casefold()
            if not chunk_id or not content or chunk_id in seen_ids or normalized in seen_content:
                return False
            seen_ids.add(chunk_id)
            seen_content.add(normalized)
            target.append(value)
            return True

        for rank, chunk in enumerate(retrieved_chunks, start=1):
            add(
                top_and_context,
                chunk.model_copy(
                    update={
                        "best_rank": chunk.best_rank or rank,
                        "retrieval_source": chunk.retrieval_source or "retrieval",
                    }
                ),
            )
            context = chunk.context or {}
            for source in context.get("sources") or []:
                if source.get("relation") == "anchor":
                    continue
                added = add(
                    top_and_context,
                    Candidate(
                        chunk_id=str(source.get("chunk_id") or ""),
                        kb_id=chunk.kb_id,
                        document_id=str(source.get("document_id") or chunk.document_id),
                        index_version=str(
                            source.get("index_version") or chunk.index_version
                            or DEFAULT_INDEX_VERSION
                        ),
                        title=str(source.get("title") or chunk.title),
                        content=str(source.get("content") or ""),
                        retrieval_text=source.get("content"),
                        metadata=dict(source.get("metadata") or {}),
                        retrieval_source=f"context:{source.get('relation') or 'unknown'}",
                        best_rank=None,
                    ),
                )
                context_included = context_included or added

        for chunk in candidates:
            add(
                base_pool,
                chunk.model_copy(
                    update={"retrieval_source": chunk.retrieval_source or "retrieval"}
                ),
            )

        reserved_base = min(MIN_BASE_POOL_CANDIDATES, len(base_pool))
        top_limit = MAX_EVIDENCE_CANDIDATES - reserved_base
        selected = top_and_context[:top_limit]
        selected.extend(base_pool[: MAX_EVIDENCE_CANDIDATES - len(selected)])
        return selected, context_included

    @staticmethod
    def _validate_model_output(
        raw: dict,
        *,
        candidate_count: int,
        max_items: int,
    ) -> tuple[list[dict[str, Any]], list[int]]:
        if not isinstance(raw, dict) or not isinstance(raw.get("aspects"), list):
            raise InvalidEvidenceOutput("invalid evidence response: aspects must be an array")
        if not raw["aspects"]:
            raise InvalidEvidenceOutput("invalid evidence response: aspects cannot be empty")

        validated: list[dict[str, Any]] = []
        selected: list[int] = []
        selected_seen: set[int] = set()
        aspect_names: set[str] = set()
        for item in raw["aspects"]:
            if not isinstance(item, dict):
                raise InvalidEvidenceOutput("invalid evidence aspect")
            aspect = str(item.get("aspect") or "").strip()
            if not aspect or len(aspect) > MAX_ASPECT_CHARS or aspect in aspect_names:
                raise InvalidEvidenceOutput("invalid or duplicate evidence aspect")
            aspect_names.add(aspect)
            references = item.get("evidence")
            if not isinstance(references, list):
                raise InvalidEvidenceOutput("evidence references must be an array")
            local_seen: set[int] = set()
            normalized_references: list[dict[str, Any]] = []
            for reference in references:
                if not isinstance(reference, dict):
                    raise InvalidEvidenceOutput("invalid evidence reference")
                index = reference.get("index")
                role = reference.get("role")
                if type(index) is not int or index < 0 or index >= candidate_count:
                    raise InvalidEvidenceOutput("evidence index out of range")
                if index in local_seen:
                    raise InvalidEvidenceOutput("duplicate evidence index in aspect")
                if role not in {"core", "supporting"}:
                    raise InvalidEvidenceOutput("invalid evidence role")
                local_seen.add(index)
                normalized_references.append({"index": index, "role": role})
                if index not in selected_seen:
                    selected_seen.add(index)
                    selected.append(index)
            validated.append({"aspect": aspect, "evidence": normalized_references})
        if len(selected) > max_items:
            raise InvalidEvidenceOutput("selected evidence exceeds max_items")
        return validated, selected


__all__ = [
    "EVIDENCE_ORCHESTRATION_PROMPT",
    "EvidenceOrchestrationResult",
    "EvidenceOrchestrationService",
    "prompt_sha256",
]

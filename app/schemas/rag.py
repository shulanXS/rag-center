import json
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.core.config import settings
from app.core.index_versions import DEFAULT_INDEX_VERSION
from app.schemas.base import (
    EvidenceMetadata,
    EvidenceRole,
    EvidenceStatus,
    RetrievalMetadata,
    RunMetadata,
)

#: The tier names the API accepts. ``speed`` / ``balanced`` / ``quality``
#: are the three points on the latency/quality curve; a request may pick
#: one, and may not configure the pipeline behind it.
RetrieveTier = Literal["speed", "balanced", "quality"]
__all__ = [
    "EvidenceGroup",
    "EvidenceGroupItem",
    "EvidenceItem",
    "EvidenceMetadata",
    "EvidencePack",
    "EvidenceRole",
    "EvidenceStatus",
    "KnowledgeBaseQueryRequest",
    "QueryProcessingMetadata",
    "RetrievalMetadata",
    "RetrievalScopeRequest",
    "RetrievalAblation",
    "RetrieveContextMetadata",
    "RetrieveData",
    "RetrieveEvidenceMetadata",
    "RetrieveGraphInjectionMetadata",
    "RetrieveMetadata",
    "RetrieveTier",
    "RetrieveRequest",
    "RetrieveRerankMetadata",
    "RetrievedChunkContext",
    "RetrievedChunkContextSource",
    "RetrievedChunkData",
    "RunMetadata",
    "parse_ablation_header",
]


class KnowledgeBaseQueryRequest(BaseModel):
    #: Unknown fields are rejected. The request used to carry four option
    #: objects that overrode the profile; silently ignoring them after
    #: their removal would let a client believe it configured a run that
    #: the server ran on defaults.
    model_config = ConfigDict(extra="forbid")

    kb_id: str | None = Field(default=None, min_length=1, max_length=36)
    kb_ids: list[str] | None = Field(default=None, min_length=1)
    user_id: str = Field(min_length=1, max_length=128)
    query: str = Field(min_length=1)

    @model_validator(mode="after")
    def normalize_kb_scope(self) -> Self:
        if self.kb_ids:
            normalized = [item.strip() for item in self.kb_ids if item and item.strip()]
        elif self.kb_id and self.kb_id.strip():
            normalized = [self.kb_id.strip()]
        else:
            raise ValueError("kb_id 或 kb_ids 必须提供一个")

        if not normalized:
            raise ValueError("kb_ids 不能为空")

        deduped: list[str] = []
        seen: set[str] = set()
        for kb_id in normalized:
            if kb_id in seen:
                continue
            seen.add(kb_id)
            deduped.append(kb_id)

        if len(deduped) > settings.multi_kb_max:
            raise ValueError(f"kb_ids 数量不能超过 {settings.multi_kb_max}")

        self.kb_ids = deduped
        self.kb_id = deduped[0]
        return self

    @model_validator(mode="after")
    def validate_query(self) -> Self:
        stripped = self.query.strip()
        if not stripped:
            raise ValueError("query 不能为空")
        if len(stripped) > settings.query_max_length:
            raise ValueError(f"query 长度不能超过 {settings.query_max_length}")
        self.query = stripped
        return self


class RetrievalScopeRequest(KnowledgeBaseQueryRequest):
    index_version: str | None = Field(default=None, pattern=r"^v[1-9][0-9]*$")


class RetrievalAblation(BaseModel):
    """Evaluation-only pins for a tier's stages.

    This is **not** a product surface, and it is deliberately not a
    request field. It travels in the ``X-Eval-Ablation`` header, so a
    product client cannot reach it at all: the body of a retrieve
    request is exactly "which tier, which scope, which query".

    The evaluation protocol needs to compare a tier against itself with
    one stage closed, or the gate is unfalsifiable — and it needs one
    shared candidate pool wider than a tier returns, so that two rerank
    providers can be compared over the same retrieval.

    The rules keep this from becoming a second configuration language:

    * a stage the tier declares ``off`` is a hard floor and cannot be
      opened;
    * a stage the tier declares ``on`` may only be closed;
    * a stage the tier leaves ``adaptive`` may be pinned either way —
      that is the tier's own delegation being exercised;
    * ``pool_k`` may only widen the returned pool.

    None of it can change the tier, the retrieval mode or the branch
    widths, so a tier still means exactly what it says.
    """

    rewrite: bool | None = None
    rerank: bool | None = None
    evidence: bool | None = None
    pool_k: int | None = Field(default=None, ge=1, le=50)


def parse_ablation_header(raw: str | None) -> RetrievalAblation | None:
    """Parse the evaluation-only ablation header.

    The ablation travels in a header rather than the request body so
    that the retrieve request has exactly one configuration input — the
    tier. A body field would be a public surface, and a public surface
    that can turn a ``speed`` run into a ``quality`` run is the very
    "request-side override" this architecture removed.

    A malformed header is an error rather than a silently ignored one:
    a harness that believes it pinned a stage and did not would report
    a comparison that never happened.
    """
    if raw is None or not raw.strip():
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"X-Eval-Ablation 不是合法的 JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("X-Eval-Ablation 必须是一个 JSON 对象")
    try:
        return RetrievalAblation.model_validate(payload)
    except ValidationError as exc:
        raise ValueError(f"X-Eval-Ablation 字段不合法: {exc}") from exc


class RetrieveRequest(RetrievalScopeRequest):
    #: The tier is the *whole* configuration input. The request may pick
    #: a point on the latency/quality curve; it may not configure the
    #: pipeline behind it.
    tier: RetrieveTier | None = None
    observability_enabled: bool | None = None


class RetrievedChunkData(BaseModel):
    kb_id: str
    kb_name: str | None = None
    document_id: str
    chunk_id: str
    title: str
    content: str
    retrieval_text: str | None = None
    index_version: str = DEFAULT_INDEX_VERSION
    section_id: str | None = None
    parent_section_id: str | None = None
    order_index: int | None = None
    score: float
    vector_score: float | None = None
    bm25_score: float | None = None
    vector_rank: int | None = None
    bm25_rank: int | None = None
    retrieval_source: str | None = None
    rerank_score: float | None = None
    metadata: dict | None = None
    context: "RetrievedChunkContext | None" = None


class RetrievedChunkContextSource(BaseModel):
    chunk_id: str
    relation: Literal["anchor", "previous", "next", "same_section", "parent_section", "reference"]
    content: str | None = None
    document_id: str | None = None
    title: str | None = None
    metadata: dict | None = None


class RetrievedChunkContext(BaseModel):
    content: str
    chunk_ids: list[str]
    sources: list[RetrievedChunkContextSource]
    latency_ms: int | None = None
    degraded: bool = False
    error: str | None = None


class RetrieveContextMetadata(BaseModel):
    executed: bool = False
    anchor_count: int = 0
    expanded_anchor_count: int = 0
    supplemental_chunk_count: int = 0
    deduplicated_count: int = 0
    latency_ms: int = 0
    degraded: bool = False
    error: str | None = None


class RetrieveRerankMetadata(BaseModel):
    enabled: bool
    provider: str
    llm_provider: str | None = None
    model: str | None = None
    top_n: int | None = None
    candidate_count: int = 0
    returned_count: int | None = None
    latency_ms: int | None = None
    degraded: bool = False
    error: str | None = None
    #: Why the gate ran or skipped the rerank. It is reported even when
    #: the stage ran, because the tier is only predictable in practice
    #: if the client can see what the gate decided.
    gate_reason: str | None = None


class QueryProcessingMetadata(BaseModel):
    enabled: bool
    strategy: str
    raw_query: str
    effective_query: str
    search_query: str
    latency_ms: int
    synonym_expansions: list[str] = Field(default_factory=list)
    synonym_enabled: bool = False
    synonym_applied: bool = False
    degraded: bool = False
    degraded_reason: str | None = None
    #: Why the rewrite gate ran or skipped the rewrite.
    gate_reason: str | None = None


class RetrieveGraphInjectionMetadata(BaseModel):
    executed: bool = False
    seed_count: int = 0
    candidate_count: int = 0
    injected_count: int = 0
    latency_ms: int = 0
    degraded: bool = False
    error: str | None = None


class EvidenceItem(BaseModel):
    evidence_id: str
    chunk_id: str
    kb_id: str
    document_id: str
    title: str
    heading_path: str | None = None
    index_version: str
    content: str
    source: str
    retrieved_rank: int | None = None
    rounds: list[int] = Field(default_factory=list)
    query_ids: list[str] = Field(default_factory=list)


class EvidenceGroupItem(BaseModel):
    evidence_id: str
    role: EvidenceRole


class EvidenceGroup(BaseModel):
    aspect: str
    evidence: list[EvidenceGroupItem]
    covered: bool


class EvidencePack(BaseModel):
    status: EvidenceStatus
    missing_aspects: list[str] = Field(default_factory=list)
    groups: list[EvidenceGroup] = Field(default_factory=list)
    items: list[EvidenceItem] = Field(default_factory=list)


class RetrieveEvidenceMetadata(EvidenceMetadata):
    """The evidence metadata of the retrieve path.

    It inherits the shared fields (status, counts, degradation) from
    :class:`app.schemas.base.EvidenceMetadata` and adds the ones that
    only the retrieve path knows about.
    """

    enabled: bool = False
    executed: bool = False
    candidate_count: int = 0
    rerank_enabled: bool = False
    context_sources_included: bool = False


class RetrieveMetadata(RunMetadata):
    """The metadata of a retrieve run.

    It inherits the shared run fields (``log_id``, ``trace_id``,
    ``latency_ms``, ``retrieval``) from
    :class:`app.schemas.base.RunMetadata`.
    """

    top_k: int
    vector_store: str
    retrieval_stats: dict | None = None
    candidate_filter: dict | None = None
    graph_injection: RetrieveGraphInjectionMetadata | None = None
    context: RetrieveContextMetadata | None = None
    evidence: RetrieveEvidenceMetadata = Field(default_factory=RetrieveEvidenceMetadata)
    rerank: RetrieveRerankMetadata
    query_processing: QueryProcessingMetadata | None = None


class RetrieveData(BaseModel):
    query: str
    kb_id: str
    kb_ids: list[str]
    retrieved_chunks: list[RetrievedChunkData]
    evidence_pack: EvidencePack | None = None
    metadata: RetrieveMetadata

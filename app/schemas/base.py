"""The base types every run's metadata is built from.

The retrieve response and the Research response used to declare their
metadata **twice**: the fields they have in common (``log_id``,
``trace_id``, ``latency_ms``, ``retrieval``) were written out again in
each of them. Every change to a shared field therefore had to be made
twice, and the two could drift.

This module declares the shared parts **once**:

* :class:`RunMetadata` — what every run has: its id, its trace, how
  long it took and the retrieval configuration it ran under;
* :class:`RetrievalMetadata` — what every retrieval run did;
* :class:`EvidenceMetadata` — what every evidence build has;
* :class:`UsageMetadata` — what every model call has.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

#: The status of an evidence pack.
EvidenceStatus = Literal["complete", "partial", "missing"]

#: The role of one evidence item for one aspect.
EvidenceRole = Literal["core", "supporting"]


class RetrievalMetadata(BaseModel):
    """What a run's retrieval actually did.

    The field names are the *stage* names, so a client that shows the
    three tiers can render this object directly. ``task`` separates the
    retrieve path from the Research path without either of them
    declaring its own copy of the configuration.
    """

    task: str = "retrieve"
    tier: str
    mode: str
    top_k: int
    dense_k: int
    sparse_k: int | None = None
    rewrite_policy: str
    rerank_policy: str
    evidence_policy: str
    kb_count: int = 0
    #: The gate's verdict, filled in by the path that ran the stage.
    rewrite_gate_reason: str | None = None
    rerank_gate_reason: str | None = None


class RunMetadata(BaseModel):
    """The metadata every run shares.

    Both the retrieve response and the Research response report the
    same four things: which run this was, which trace it belongs to,
    how long it took and what retrieval it ran.
    """

    log_id: str
    trace_id: str | None = None
    latency_ms: int
    retrieval: RetrievalMetadata | None = None


class EvidenceMetadata(BaseModel):
    """The metadata every evidence build shares.

    The retrieve path reports how many candidates the selector saw and
    how many became evidence; the Research path reports the status of
    the pack it built. The shared part is the *count* and the
    *degradation*, which both paths can report.
    """

    status: EvidenceStatus | None = None
    evidence_count: int = 0
    output_chars: int = 0
    budget_exceeded: bool = False
    latency_ms: int = 0
    degraded: bool = False
    error: str | None = None


class UsageMetadata(BaseModel):
    """The token usage of a model call."""

    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


__all__ = [
    "EvidenceMetadata",
    "EvidenceRole",
    "EvidenceStatus",
    "RetrievalMetadata",
    "RunMetadata",
    "UsageMetadata",
]

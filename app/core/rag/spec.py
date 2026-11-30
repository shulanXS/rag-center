"""The run specification: the tier, compiled.

A :class:`RunSpec` is the **product** half of a retrieval run's
input: the tier's projection onto the configuration the kernel
executes, plus the stages that sit outside the kernel's plan loop. The
kernel's own input is
:class:`~app.core.rag.kernel.KernelRequest`, which carries the scope,
the plan and the budget — the kernel's business, built where the kernel
runs. Splitting them this way keeps one owner per field: a number
that two objects both hold is a number that can disagree.

The spec is *compiled*, not assembled by hand. :class:`RunSpecBuilder`
is the only place that translates "a request plus a tier" into a spec.

There used to be three sources of truth to merge — the product
contract, the tenant plan and the request — with the plan acting as a
ceiling and the ``custom`` profile acting as a passthrough. All three
are gone: a tier fully determines what runs, and the request may only
say *which* tier, not how it behaves. That is why ``resolve_retrieve``
is now a projection rather than a negotiation.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from app.core.config import settings
from app.core.exceptions import AppError, ErrorCode
from app.core.rag.config import RetrievalConfig
from app.core.rag.contracts import TASK_RESEARCH
from app.core.rag.tiers import (
    ABLATABLE_STAGES,
    DEFAULT_TIER,
    RetrievalTier,
    resolve_tier,
)
from app.schemas.rag import RetrievalAblation, RetrievalMetadata, RetrieveRequest

#: The research flow reuses the ``quality`` retrieval configuration. It
#: adds the planner, the decider and the multi-round loop on top; it does
#: not declare a second retrieval strategy.
RESEARCH_TIER = "quality"


@dataclass(frozen=True, slots=True)
class RunSpec:
    """The compiled configuration of one run.

    A tier is compiled into this, and this is what the adapter hands
    to the kernel. It carries only the fields that are **not** already
    expressed by the kernel's own request, because a field that two
    objects both hold is a field that can disagree.

    The kernel's input is :class:`~app.core.rag.kernel.KernelRequest`;
    this is the *product* half of it — the tier's projection onto the
    configuration, plus the stages that sit outside the kernel's plan
    loop. Everything else (the scope, the plan, the budget, the round
    bounds) is the kernel's business and is built where the kernel runs.
    """

    #: The technical configuration the kernel executes.
    config: RetrievalConfig
    #: The evidence orchestration of the retrieve path.
    evidence_enabled: bool = False
    #: How many items the evidence pack may hold. ``None`` iff the
    #: evidence stage is off.
    evidence_max_items: int | None = None
    #: Whether the query may be rewritten. The value is the *policy*; the
    #: gate resolves it per request.
    rewrite: str = "off"
    #: Whether the kernel may run a supplement wave.
    allow_supplement: bool = False


@dataclass(frozen=True, slots=True)
class SpecResolution:
    """The outcome of compiling a spec.

    It carries the spec *and* the metadata the response reports. The
    two are produced together because they describe the same decision:
    what this run will actually do.
    """

    spec: RunSpec
    retrieval: RetrievalMetadata
    #: The resolved request, so the caller can read the effective
    #: values the spec was compiled from.
    request: RetrieveRequest


class RunSpecBuilder:
    """The one compiler of a run specification.

    A tier is the whole input: it determines the retrieval mode, the
    pool widths, the stage policies and the evidence build. The request
    contributes only its scope, its query and its tier name.
    """

    def __init__(self, *, tenant_id: str = "") -> None:
        self.tenant_id = tenant_id

    # ------------------------------------------------------------------
    # The retrieve path
    # ------------------------------------------------------------------

    def resolve_retrieve(
        self,
        request: RetrieveRequest,
        *,
        ablation: RetrievalAblation | None = None,
    ) -> SpecResolution:
        """Compile the spec of a plain retrieve run.

        ``ablation`` is the evaluation-only pin. It arrives from the API
        layer, not from the request body, so a product client cannot
        reach it — see :func:`app.schemas.rag.parse_ablation_header`.
        """
        tier = resolve_tier(request.tier or DEFAULT_TIER)
        config, evidence_enabled = _apply_ablation(
            RetrievalConfig.from_tier(tier), tier, ablation
        )
        if evidence_enabled and not settings.evidence_enabled:
            # The tier declares the stage, but this deployment has not
            # enabled it. That is a deployment limit, not a tier
            # decision — the same shape as the rewrite and rerank gates.
            evidence_enabled = False
        resolved_request = request.model_copy(update={"tier": tier.name})
        retrieval = _retrieval_metadata(tier=tier, request=request, config=config)
        spec = RunSpec(
            config=config,
            evidence_enabled=evidence_enabled,
            evidence_max_items=tier.evidence_max_items,
            rewrite=config.rewrite,
        )
        return SpecResolution(spec=spec, retrieval=retrieval, request=resolved_request)

    # ------------------------------------------------------------------
    # The Research path
    # ------------------------------------------------------------------

    def resolve_research(
        self,
        request: RetrieveRequest,
    ) -> SpecResolution:
        """Compile the spec of a Research run.

        Research is not a fourth tier: it is the ``quality`` retrieval
        configuration plus a planner, a decider and a multi-round loop.
        Its retrieval configuration is therefore *read* from the tier,
        not declared a second time.

        The loop's own bounds — the round count, the candidate count and
        the LLM budget — are the Research flow's business, not the
        retrieval strategy's, so they stay in
        :mod:`app.services.research_limits` where the service reads
        them. A spec that carried them would have been a second copy of
        a number the service already owns.
        """
        tier = resolve_tier(RESEARCH_TIER)
        config = RetrievalConfig.from_tier(tier)
        # The planner has already rewritten the query into its own
        # sub-queries. Running the retrieve-stage rewrite on top of them
        # would rewrite a rewritten query, so Research closes that stage.
        config = replace(config, rewrite="off")
        resolved_request = request.model_copy(update={"tier": tier.name})
        retrieval = _retrieval_metadata(
            tier=tier, request=request, config=config, task=TASK_RESEARCH, evidence_policy="off"
        )
        spec = RunSpec(
            config=config,
            evidence_enabled=False,
            evidence_max_items=None,
            rewrite="off",
            allow_supplement=True,
        )
        return SpecResolution(spec=spec, retrieval=retrieval, request=resolved_request)


def _apply_ablation(
    config: RetrievalConfig,
    tier: RetrievalTier,
    ablation: RetrievalAblation | None,
) -> tuple[RetrievalConfig, bool]:
    """Pin the stages of a tier for an ablation run.

    The rules are what keep this from becoming a second configuration
    language. An ablation may pin any stage, but it **cannot** change
    the tier, the retrieval mode or the branch widths — so a tier still
    means the recall strategy it declares, and the only thing an
    evaluation can do is force the stages that sit around that recall.
    That is exactly the comparison the protocol needs: the same recall,
    with the model calls on and off.

    The three rules, enforced:

    * a stage the tier declares ``off`` is a hard floor and cannot be
      opened — otherwise a ``speed`` ablation could quietly become a
      ``quality`` run and the tier would stop meaning anything;
    * a stage the tier declares ``on`` may only be closed — the
      comparison is "with and without", never "more than";
    * a stage the tier leaves ``adaptive`` may be pinned either way —
      that is the tier's own delegation being exercised.

    The second return value is the evidence policy, which the caller
    needs because evidence is not a field of :class:`RetrievalConfig`.
    """
    evidence = tier.evidence
    if ablation is None:
        return config, evidence == "on"

    updates: dict[str, Any] = {}
    for stage in ABLATABLE_STAGES:
        forced = getattr(ablation, stage, None)
        if forced is None:
            continue
        declared = getattr(tier, stage)
        if declared == "off" and forced:
            raise AppError(
                ErrorCode.PARAM_ERROR,
                msg=f"档位 {tier.name} 的 {stage} 阶段声明为关，不能被打开",
                context={"tier": tier.name, "stage": stage, "declared": declared},
            )
        if declared == "on" and not forced:
            # Closing a stage the tier declares ``on`` is allowed: that
            # is the ablation the protocol needs.
            policy = "off"
        else:
            policy = "on" if forced else "off"
        if stage == "evidence":
            evidence = policy
        else:
            updates[stage] = policy

    if ablation.pool_k is not None:
        if ablation.pool_k < config.top_k:
            raise AppError(
                ErrorCode.PARAM_ERROR,
                msg=f"候选池不能小于最终返回数：{ablation.pool_k} < {config.top_k}",
                context={"tier": tier.name},
            )
        updates["top_k"] = ablation.pool_k

    return (replace(config, **updates) if updates else config), evidence == "on"


def _retrieval_metadata(
    *,
    tier: RetrievalTier,
    request: RetrieveRequest,
    config: RetrievalConfig | None = None,
    task: str = "retrieve",
    evidence_policy: str | None = None,
) -> RetrievalMetadata:
    effective = config or RetrievalConfig.from_tier(tier)
    return RetrievalMetadata(
        task=task,
        tier=tier.name,
        mode=effective.mode,
        top_k=effective.top_k,
        dense_k=effective.vector_top_k or tier.dense_k,
        sparse_k=effective.bm25_top_k,
        rewrite_policy=effective.rewrite,
        rerank_policy=effective.rerank,
        evidence_policy=evidence_policy or tier.evidence,
        kb_count=len(request.kb_ids or []),
    )


__all__ = [
    "RESEARCH_TIER",
    "RunSpec",
    "RunSpecBuilder",
    "SpecResolution",
]

from app.core.config import settings
from app.core.rag.gate import GateDecision, decide_rewrite
from app.core.rag.tiers import StagePolicy
from app.providers.llm.base import LLMProvider
from app.providers.query.base import KnowledgeBaseQueryContext, QueryProcessResult
from app.providers.query.llm_rewrite import LLMRewriteQueryProcessor
from app.providers.query.noop import NoopQueryProcessor
from app.providers.query.synonym_expander import expand_synonyms


class QueryProcessorPipeline:
    """The query transformation stage of the retrieval pipeline.

    The tier's ``rewrite`` policy is the input: ``off`` and ``on`` are
    the tier's own declaration, and ``adaptive`` asks the gate. The gate
    is a pure function of the query text, so the decision costs nothing
    and can be explained in the response.
    """

    def __init__(self, *, llm_provider: LLMProvider | None = None) -> None:
        self.noop_processor = NoopQueryProcessor()
        self.rewrite_processor = LLMRewriteQueryProcessor(llm_provider)

    async def process(
        self,
        raw_query: str,
        *,
        kb: KnowledgeBaseQueryContext,
        rewrite: StagePolicy = "off",
    ) -> tuple[QueryProcessResult, GateDecision]:
        """Transform the query and report what the gate decided."""
        decision = self._decide(raw_query, rewrite)
        if decision.run:
            base_result = await self.rewrite_processor.process(raw_query, kb=kb)
        else:
            base_result = await self.noop_processor.process(raw_query)

        # Synonym expansion belongs to the knowledge base, not to a
        # request: a base whose settings declare synonyms gets them
        # expanded, and one that does not gets nothing. It used to be a
        # per-request switch, which meant the same question could be
        # answered from different queries depending on who asked.
        synonym_enabled = bool((kb.settings or {}).get("synonyms"))
        expand_result = expand_synonyms(
            base_result.effective_query,
            kb.settings if synonym_enabled else None,
        )
        return (
            QueryProcessResult(
                raw_query=base_result.raw_query,
                effective_query=base_result.effective_query,
                search_query=expand_result.search_query,
                strategy=base_result.strategy,
                latency_ms=base_result.latency_ms,
                synonym_expansions=expand_result.synonym_expansions,
                synonym_enabled=synonym_enabled,
                synonym_applied=expand_result.synonym_applied,
                degraded=base_result.degraded,
                degraded_reason=base_result.degraded_reason,
                rewrite_attempted=base_result.rewrite_attempted,
                gate_reason=decision.reason,
            ),
            decision,
        )

    @staticmethod
    def _decide(raw_query: str, rewrite: StagePolicy) -> GateDecision:
        """Resolve the tier's policy against the deployment switch.

        A deployment that has no rewrite model configured cannot perform
        one, and asking it to would fail the whole run instead of
        returning an unrewritten query. That is a deployment limit, not
        a tier decision, so it is applied before the gate.
        """
        if rewrite != "off" and not settings.query_rewrite_enabled:
            return GateDecision(False, "disabled_by_deployment")
        return decide_rewrite(raw_query, policy=rewrite)

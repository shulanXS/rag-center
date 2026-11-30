"""Synonym expansion belongs to the knowledge base, not to a request.

It used to be a per-request switch (``QueryOptions.synonym_enabled``),
which meant the same question could be answered from different search
queries depending on who asked — and the evaluation harness had to pin
it off in every group to get comparable numbers. It follows the base's
own settings now: a base that declares synonyms gets them expanded, and
one that does not gets nothing.
"""

import asyncio

from app.providers.query.base import KnowledgeBaseQueryContext
from app.providers.query.pipeline import QueryProcessorPipeline


def _kb(*, with_synonyms: bool = True) -> KnowledgeBaseQueryContext:
    settings = {}
    if with_synonyms:
        settings["synonyms"] = [
            {
                "terms": ["价保"],
                "expand": ["价格保护", "退差价"],
            }
        ]
    return KnowledgeBaseQueryContext(
        name="电商知识库",
        description=None,
        settings=settings,
    )


def _process(query: str, *, kb: KnowledgeBaseQueryContext, rewrite="off"):
    result, gate = asyncio.run(
        QueryProcessorPipeline().process(query, kb=kb, rewrite=rewrite)
    )
    return result, gate


def test_a_base_that_declares_synonyms_expands_them():
    result, _ = _process("这个商品支持价保吗", kb=_kb())

    assert result.search_query == "这个商品支持价保吗 价格保护 退差价"
    assert result.synonym_enabled is True
    assert result.synonym_applied is True


def test_a_base_that_declares_no_synonyms_expands_nothing():
    result, _ = _process("这个商品支持价保吗", kb=_kb(with_synonyms=False))

    assert result.search_query == "这个商品支持价保吗"
    assert result.synonym_enabled is False
    assert result.synonym_applied is False


def test_expansion_is_reported_in_the_query_metadata():
    """The client must be able to see the query that actually ran."""
    result, _ = _process("这个商品支持价保吗", kb=_kb())
    assert result.should_expose_metadata() is True


def test_the_rewrite_gate_reason_is_reported(monkeypatch):
    _, gate = _process("这个商品支持价保吗", kb=_kb(), rewrite="off")
    assert gate.run is False
    assert gate.reason == "policy_off"

    monkeypatch.setattr("app.providers.query.pipeline.settings.query_rewrite_enabled", True)
    _, gate = _process("退款多久到账", kb=_kb(), rewrite="adaptive")
    assert gate.run is False
    assert gate.reason == "query_self_contained"


def test_a_deployment_without_a_rewrite_model_falls_back_to_the_raw_query():
    """A deployment limit is applied before the gate, not as a tier rule."""
    _, gate = _process("这个怎么处理", kb=_kb(), rewrite="on")
    assert gate.run is False
    assert gate.reason == "disabled_by_deployment"

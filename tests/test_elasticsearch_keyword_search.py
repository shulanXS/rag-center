from app.core.index_versions import LEGACY_INDEX_VERSION
from app.providers.keyword_search.elasticsearch import (
    _build_single_kb_payload,
    _rrf_fuse_hits,
)


def test_legacy_search_requires_meaningful_term_overlap():
    payload = _build_single_kb_payload(
        query="SC编号、CCC认证和ISBN分别对应哪些商品类目？",
        tenant_id="tenant-a",
        kb_id="kb-a",
        index_version=LEGACY_INDEX_VERSION,
        top_k=5,
    )

    multi_match = payload["query"]["bool"]["must"][0]["multi_match"]
    assert multi_match == {
        "query": "SC编号、CCC认证和ISBN分别对应哪些商品类目？",
        "fields": ["metadata.heading_path^2", "content^2", "title"],
        "type": "cross_fields",
        "minimum_should_match": "50%",
    }
    assert payload["size"] == 5


def test_contextual_index_keeps_retrieval_text_search():
    payload = _build_single_kb_payload(
        query="测试问题",
        tenant_id="tenant-a",
        kb_id="kb-a",
        index_version="contextual",
        top_k=10,
    )

    multi_match = payload["query"]["bool"]["must"][0]["multi_match"]
    assert multi_match == {
        "query": "测试问题",
        "fields": ["retrieval_text"],
    }


def test_single_kb_payload_scopes_kb_and_index_version_together():
    payload = _build_single_kb_payload(
        query="差旅标准",
        tenant_id="tenant-a",
        kb_id="kb-a",
        index_version="v1",
        top_k=20,
    )

    bool_query = payload["query"]["bool"]
    assert bool_query["filter"] == [
        {"term": {"tenant_id": "tenant-a"}},
        {"term": {"kb_id": "kb-a"}},
        {"term": {"index_version": "v1"}},
    ]
    assert bool_query["must"][0]["multi_match"]["fields"] == [
        "metadata.heading_path^2",
        "content^2",
        "title",
    ]
    assert payload["size"] == 20


def test_rrf_fusion_ranks_across_kbs():
    fused = _rrf_fuse_hits(
        [
            ("kb-a", 1, {"chunk_id": "a1", "bm25_score": 9.0}),
            ("kb-b", 1, {"chunk_id": "b1", "bm25_score": 8.0}),
            ("kb-a", 2, {"chunk_id": "a2", "bm25_score": 7.0}),
        ],
        top_k=3,
    )

    assert [hit["chunk_id"] for hit in fused] == ["a1", "b1", "a2"]
    assert fused[0]["bm25_rank"] == 1
    assert fused[0]["score"] == 1.0 / 61
    assert fused[2]["bm25_rank"] == 2

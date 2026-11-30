from __future__ import annotations

from collections import Counter

from app.core.rag.candidate import Candidate
from app.utils.markdown_splitter import is_low_information_content, normalize_content


def filter_retrieval_candidates(
    chunks: list[Candidate],
) -> tuple[list[Candidate], dict]:
    """Drop the candidates that cannot contribute evidence.

    The filter operates on the kernel's one candidate type, so it never
    has to rebuild a chunk from a dictionary to inspect it.
    """
    filtered: list[Candidate] = []
    seen_ids: set[str] = set()
    seen_content: set[str] = set()
    reasons: Counter[str] = Counter()

    for chunk in chunks:
        chunk_id = chunk.chunk_id
        metadata = chunk.metadata
        if metadata.get("chunk_type") == "reference_pointer":
            reasons["reference_pointer"] += 1
            continue
        heading_path = str(metadata.get("heading_path") or "")
        heading = heading_path.rsplit("/", 1)[-1] if heading_path else None
        content = chunk.content
        if is_low_information_content(content, heading):
            reasons["low_information"] += 1
            continue
        if chunk_id and chunk_id in seen_ids:
            reasons["duplicate_chunk_id"] += 1
            continue
        normalized = normalize_content(content)
        if normalized in seen_content:
            reasons["duplicate_content"] += 1
            continue
        if chunk_id:
            seen_ids.add(chunk_id)
        seen_content.add(normalized)
        filtered.append(chunk)

    return filtered, {
        "candidate_count_before_filter": len(chunks),
        "candidate_count_after_filter": len(filtered),
        "filtered_count": len(chunks) - len(filtered),
        "filtered_reasons": dict(reasons),
    }

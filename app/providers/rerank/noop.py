from app.core.rag.candidate import Candidate
from app.providers.rerank.base import RerankProvider


class NoopRerankProvider(RerankProvider):
    """The rerank provider that does not rerank.

    It still *returns* candidates (truncated to ``top_n``), so the
    caller never has to special-case "no rerank".
    """

    async def rerank(
        self,
        *,
        query: str,
        chunks: list[Candidate],
        top_n: int,
    ) -> list[Candidate]:
        return [
            candidate.model_copy(update={"rerank_score": None})
            for candidate in chunks[:top_n]
        ]

from abc import ABC, abstractmethod

from app.core.rag.candidate import Candidate


class RerankProviderError(RuntimeError):
    """Raised when a rerank provider cannot return a trustworthy ranking."""


class RerankProvider(ABC):
    @abstractmethod
    async def rerank(
        self,
        *,
        query: str,
        chunks: list[Candidate],
        top_n: int,
    ) -> list[Candidate]:
        """Rank the candidates and return the best ``top_n`` of them.

        The provider returns the *same* candidates it was given, with
        their ``rerank_score`` filled in — it never rebuilds them from
        a dictionary. That keeps the ranking information and the
        provenance of a candidate attached to it.
        """

from abc import ABC, abstractmethod

from app.core.rag.candidate import Candidate


class VectorStore(ABC):
    @abstractmethod
    async def add_chunks(self, chunks: list[dict]) -> None:
        pass

    @abstractmethod
    async def similarity_search(
        self,
        query_vector: list[float],
        *,
        tenant_id: str,
        kb_id: str,
        index_version: str | None = None,
        top_k: int = 5,
    ) -> list[Candidate]:
        pass

    @abstractmethod
    async def similarity_search_scope(
        self,
        query_vector: list[float],
        *,
        tenant_id: str,
        index_versions: dict[str, str],
        top_k: int = 5,
    ) -> list[Candidate]:
        """The scope search returns the kernel's candidate type.

        The store no longer emits plain dictionaries: the payload → the
        candidate conversion happens inside the store, once, so no
        caller has to know the store's row shape.
        """

    @abstractmethod
    async def delete_by_document_id(
        self, document_id: str, *, index_version: str | None = None
    ) -> None:
        pass

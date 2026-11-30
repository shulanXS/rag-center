from abc import ABC, abstractmethod

from app.core.rag.candidate import Candidate


class KeywordSearchProvider(ABC):
    name: str

    @abstractmethod
    async def add_chunks(self, chunks: list[dict]) -> None:
        pass

    @abstractmethod
    async def keyword_search(
        self,
        *,
        query: str,
        tenant_id: str,
        kb_id: str,
        index_version: str | None = None,
        top_k: int = 20,
    ) -> list[Candidate]:
        pass

    @abstractmethod
    async def keyword_search_scope(
        self,
        *,
        query: str,
        tenant_id: str,
        index_versions: dict[str, str],
        top_k: int = 20,
    ) -> list[Candidate]:
        """The scope search returns the kernel's candidate type.

        The provider no longer emits plain dictionaries: the payload →
        the candidate conversion happens inside the provider, once, so
        no caller has to know the provider's row shape.
        """

    @abstractmethod
    async def delete_by_document_id(
        self, document_id: str, *, index_version: str | None = None
    ) -> None:
        pass

    async def refresh(self) -> None:
        """Make the latest writes visible to queries.

        Optional: providers whose reads are immediately consistent (or
        that have no separate read path) do not need to implement it.
        """
        return

    async def count_by_version(
        self, *, tenant_id: str, kb_id: str, index_version: str | None
    ) -> int:
        """Number of documents currently held for one build.

        Optional: a provider that cannot report a count returns ``-1``,
        which the consistency check treats as "not comparable" rather
        than as a divergence.
        """
        return -1

    async def list_chunk_ids(
        self, *, tenant_id: str, kb_id: str, index_version: str | None
    ) -> list[str]:
        """The chunk ids currently held for one build (diagnostics)."""
        return []

    async def delete_by_kb_id(self, *, tenant_id: str, kb_id: str) -> None:
        """Remove every chunk of one knowledge base across all versions.

        Optional for providers that cannot express a KB-wide delete;
        the outbox projector degrades to a no-op in that case.
        """
        raise NotImplementedError(
            f"{self.name} does not support knowledge-base-wide deletion"
        )

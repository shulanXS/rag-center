import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import AppError, ErrorCode
from app.core.index_schema import (
    is_contextual_schema,
    normalize_schema_version,
    schema_for_index_version,
)
from app.core.logging import get_logger
from app.models.chunk import Chunk
from app.models.document import Document
from app.providers.embedding.base import EmbeddingProvider
from app.providers.embedding.openai_compatible import OpenAICompatibleEmbeddingProvider
from app.providers.keyword_search.base import KeywordSearchProvider
from app.providers.keyword_search.elasticsearch import ElasticsearchKeywordSearchProvider
from app.providers.vectorstores.base import VectorStore
from app.providers.vectorstores.pgvector import PgVectorStore
from app.repositories.chunk_repository import ChunkRepository
from app.repositories.document_repository import DocumentRepository
from app.repositories.index_version_repository import IndexVersionRepository
from app.repositories.knowledge_base_repository import KnowledgeBaseRepository
from app.schemas.document import UploadDocumentRequest
from app.services.document_ingestion import prepare_document_content
from app.services.outbox_service import OutboxService
from app.utils.id_generator import generate_uuid
from app.utils.markdown_splitter import (
    MarkdownStructuredSplitter,
    SplitPiece,
    build_retrieval_text,
)
from app.utils.status import DocumentStatus

logger = get_logger(__name__)

RETRYABLE_ERROR_CODES = {
    ErrorCode.API_TIMEOUT.code,
    ErrorCode.API_REQUEST_ERROR.code,
    ErrorCode.EMBEDDING_FAILED.code,
    ErrorCode.SYSTEM_BUSY.code,
}


def create_indexing_service(db: AsyncSession) -> "IndexingService":
    keyword_search_provider = None
    if settings.keyword_search_provider == "elasticsearch":
        keyword_search_provider = ElasticsearchKeywordSearchProvider()

    return IndexingService(
        db,
        embedding_provider=OpenAICompatibleEmbeddingProvider(),
        vector_store=PgVectorStore(db),
        keyword_search_provider=keyword_search_provider,
        text_splitter=MarkdownStructuredSplitter(
            chunk_size=settings.chunk_size,
            chunk_overlap=settings.chunk_overlap,
            table_max_rows_per_chunk=settings.table_max_rows_per_chunk,
        ),
    )


class IndexingService:
    def __init__(
        self,
        db: AsyncSession,
        *,
        embedding_provider: EmbeddingProvider,
        vector_store: VectorStore,
        keyword_search_provider: KeywordSearchProvider | None = None,
        text_splitter: MarkdownStructuredSplitter,
    ) -> None:
        self.db = db
        self.embedding_provider = embedding_provider
        self.vector_store = vector_store
        self.keyword_search_provider = keyword_search_provider
        self.text_splitter = text_splitter
        self.knowledge_base_repository = KnowledgeBaseRepository(db)
        self.document_repository = DocumentRepository(db)
        self.chunk_repository = ChunkRepository(db)
        self.index_version_repository = IndexVersionRepository(db)
        self.outbox = OutboxService(db)

    async def create_document_record(
        self, tenant_id: str, request: UploadDocumentRequest
    ) -> Document:
        logger.info(
            "BUSINESS_NODE | create_document_record_start | tenant_id=%s | kb_id=%s | title=%s | content_chars=%s",
            tenant_id,
            request.kb_id,
            request.title,
            len(request.content),
        )
        knowledge_base = await self.knowledge_base_repository.get_by_id_and_tenant(
            request.kb_id,
            tenant_id,
        )
        if knowledge_base is None:
            raise AppError(
                ErrorCode.KNOWLEDGE_BASE_NOT_FOUND,
                context={"tenant_id": tenant_id, "kb_id": request.kb_id},
            )
        await self._ensure_not_building(tenant_id, request.kb_id)

        document = Document(
            id=generate_uuid(),
            tenant_id=tenant_id,
            kb_id=request.kb_id,
            title=request.title,
            content=request.content,
            source_type="text",
            status=DocumentStatus.PROCESSING,
        )
        await self.document_repository.create(document)
        await self.db.commit()
        await self.db.refresh(document)

        logger.info(
            "BUSINESS_NODE | create_document_record_success | document_id=%s | kb_id=%s",
            document.id,
            document.kb_id,
        )
        return document

    async def create_file_document_record(
        self,
        tenant_id: str,
        *,
        kb_id: str,
        title: str,
        source_file_path: str,
        source_filename: str,
        document_id: str | None = None,
    ) -> Document:
        logger.info(
            "BUSINESS_NODE | create_file_document_record_start | tenant_id=%s | kb_id=%s | "
            "title=%s | source_filename=%s",
            tenant_id,
            kb_id,
            title,
            source_filename,
        )
        knowledge_base = await self.knowledge_base_repository.get_by_id_and_tenant(kb_id, tenant_id)
        if knowledge_base is None:
            raise AppError(
                ErrorCode.KNOWLEDGE_BASE_NOT_FOUND,
                context={"tenant_id": tenant_id, "kb_id": kb_id},
            )
        await self._ensure_not_building(tenant_id, kb_id)

        document = Document(
            id=document_id or generate_uuid(),
            tenant_id=tenant_id,
            kb_id=kb_id,
            title=title,
            content="",
            source_type="text",
            source_file_path=source_file_path,
            source_filename=source_filename,
            status=DocumentStatus.PROCESSING,
        )
        await self.document_repository.create(document)
        await self.db.commit()
        await self.db.refresh(document)

        logger.info(
            "BUSINESS_NODE | create_file_document_record_success | document_id=%s | kb_id=%s",
            document.id,
            document.kb_id,
        )
        return document

    async def index_existing_document(self, document_id: str, *, reparse: bool = False) -> int:
        document = await self.document_repository.get_by_id(document_id)
        if document is None:
            logger.warning(
                "BUSINESS_NODE | index_existing_document_skip | document_id=%s | reason=not_found",
                document_id,
            )
            return 0

        if document.status != DocumentStatus.PROCESSING:
            logger.info(
                "BUSINESS_NODE | index_existing_document_skip | document_id=%s | status=%s",
                document_id,
                document.status,
            )
            return 0

        logger.info(
            "BUSINESS_NODE | index_existing_document_start | document_id=%s | kb_id=%s | title=%s",
            document.id,
            document.kb_id,
            document.title,
        )

        needs_prepare = bool(document.source_file_path) and (
            reparse or not document.content.strip()
        )
        if needs_prepare:
            try:
                parsed = await prepare_document_content(
                    content=document.content if not reparse and document.content.strip() else None,
                    file_path=document.source_file_path,
                    filename=document.source_filename,
                )
                document.content = parsed.content
                document.source_type = parsed.source_type
                await self.db.commit()
                await self.db.refresh(document)
            except AppError as exc:
                await self.db.rollback()
                self._mark_failed(document, exc.msg)
                logger.error(
                    "BUSINESS_NODE | index_existing_document_parse_failed | document_id=%s | "
                    "code=%s | msg=%s",
                    document.id,
                    exc.code,
                    exc.msg,
                )
                return 0
            except Exception as exc:
                await self.db.rollback()
                self._mark_failed(document, f"文档解析失败: {exc}")
                logger.exception(
                    "BUSINESS_NODE | index_existing_document_parse_unhandled | document_id=%s",
                    document.id,
                )
                return 0

        if not document.content.strip():
            await self._mark_failed(document, ErrorCode.DOCUMENT_CONTENT_EMPTY.msg)
            return 0

        try:
            knowledge_base = await self.knowledge_base_repository.get_by_id(document.kb_id)
            if knowledge_base is None:
                raise AppError(ErrorCode.KNOWLEDGE_BASE_NOT_FOUND)
            chunk_count = await self._index_document_content(
                document,
                index_version=knowledge_base.active_index_version,
            )
            await self.document_repository.update_status(
                document, status=DocumentStatus.SUCCESS
            )
            await self.db.commit()
            logger.info(
                "BUSINESS_NODE | index_existing_document_success | document_id=%s | kb_id=%s | "
                "chunk_count=%s | keyword_search=%s",
                document.id,
                document.kb_id,
                chunk_count,
                self.keyword_search_provider.name if self.keyword_search_provider else None,
            )
            return chunk_count
        except AppError as exc:
            await self.db.rollback()
            if exc.code in RETRYABLE_ERROR_CODES:
                logger.warning(
                    "BUSINESS_NODE | index_existing_document_retryable | document_id=%s | code=%s | msg=%s",
                    document.id,
                    exc.code,
                    exc.msg,
                )
                raise
            await self._mark_failed(document, exc.msg)
            logger.error(
                "BUSINESS_NODE | index_existing_document_failed | document_id=%s | code=%s | msg=%s",
                document.id,
                exc.code,
                exc.msg,
            )
            return 0
        except Exception as exc:
            await self.db.rollback()
            if isinstance(
                exc,
                (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError, ConnectionError),
            ):
                logger.warning(
                    "BUSINESS_NODE | index_existing_document_retryable | document_id=%s | error=%s",
                    document.id,
                    str(exc),
                )
                raise
            logger.exception(
                "BUSINESS_NODE | index_existing_document_unhandled | document_id=%s",
                document.id,
            )
            await self._mark_failed(document, str(exc))
            return 0

    async def index_document_version(
        self,
        document: Document,
        *,
        index_version: str,
        commit: bool = False,
        schema_version: str | None = None,
        build_id: str | None = None,
    ) -> int:
        """Index one document into ``index_version``.

        ``commit`` controls the transaction boundary explicitly. The
        caller owns it:

        * ``False`` (default) — the caller commits after this call.
          Used by the in-process rebuild which batches many documents
          into one transaction.
        * ``True`` — this call commits on success. Used by the Celery
          batch task, which commits **per document** so that a single
          bad document cannot roll back the whole batch. This is the
          fix for the silent data-loss defect where the batch task
          flushed without committing and the session close rolled
          everything back.

        ``schema_version`` and ``build_id`` describe the build the
        chunks belong to. When they are not given they are resolved
        from the index version row, so the format of the index is never
        inferred from the generation name.
        """
        if not document.content.strip():
            raise AppError(ErrorCode.DOCUMENT_CONTENT_EMPTY)
        resolved_schema, resolved_build_id = await self._resolve_build_identity(
            document=document,
            index_version=index_version,
            schema_version=schema_version,
            build_id=build_id,
        )
        chunk_count = await self._index_document_content(
            document,
            index_version=index_version,
            schema_version=resolved_schema,
            build_id=resolved_build_id,
        )
        if commit:
            await self.db.commit()
        return chunk_count

    async def _resolve_build_identity(
        self,
        *,
        document: Document,
        index_version: str,
        schema_version: str | None,
        build_id: str | None,
    ) -> tuple[str, str | None]:
        """Resolve the schema format and build identity of a build.

        The index version row is the authoritative source. When it is
        unavailable (for example for a knowledge base that has no
        explicit version row yet) the schema falls back to the
        generation name and the build identity stays ``None``.
        """
        if schema_version is not None and build_id is not None:
            return normalize_schema_version(schema_version), build_id
        item = await self.index_version_repository.get(
            document.tenant_id,
            document.kb_id,
            index_version,
        )
        if item is None:
            return (
                normalize_schema_version(
                    schema_version or schema_for_index_version(index_version)
                ),
                build_id,
            )
        return (
            normalize_schema_version(schema_version or item.schema_version),
            build_id or item.build_id,
        )

    async def _index_document_content(
        self,
        document: Document,
        *,
        index_version: str,
        schema_version: str | None = None,
        build_id: str | None = None,
    ) -> int:
        pieces: list[SplitPiece] = self.text_splitter.split(
            document.content,
            document_id=document.id,
            index_version=index_version,
        )
        if not pieces:
            raise AppError(ErrorCode.DOCUMENT_CONTENT_EMPTY)

        logger.info(
            "BUSINESS_NODE | document_split_success | document_id=%s | chunk_count=%s",
            document.id,
            len(pieces),
        )

        is_contextual_index = is_contextual_schema(schema_version)
        searchable_pieces: list[SplitPiece] = []
        pointer_pieces: list[SplitPiece] = []
        for piece in pieces:
            if piece.metadata.get("chunk_type") == "reference_pointer":
                pointer_pieces.append(piece)
            else:
                searchable_pieces.append(piece)

        retrieval_texts = [
            build_retrieval_text(
                title=document.title,
                heading_path=str(piece.metadata.get("heading_path") or ""),
                content=piece.text,
            )
            for piece in searchable_pieces
        ]
        texts = (
            retrieval_texts if is_contextual_index else [piece.text for piece in searchable_pieces]
        )
        embeddings = await self.embedding_provider.embed_texts(texts) if searchable_pieces else []

        searchable_chunks: list[dict] = []
        for index, piece in enumerate(searchable_pieces):
            retrieval_text = retrieval_texts[index] if is_contextual_index else None
            embedding = embeddings[index]
            piece_metadata = dict(piece.metadata)
            raw_section_id = piece_metadata.pop("section_id", None)
            raw_parent_section_id = piece_metadata.pop("parent_section_id", None)
            raw_order_index = piece_metadata.pop("order_index", None)
            section_id = raw_section_id if is_contextual_index else None
            parent_section_id = raw_parent_section_id if is_contextual_index else None
            order_index = raw_order_index if is_contextual_index else None
            piece_metadata["parser"] = document.source_type
            searchable_chunks.append(
                {
                    "chunk_id": generate_uuid(),
                    "tenant_id": document.tenant_id,
                    "kb_id": document.kb_id,
                    "document_id": document.id,
                    "title": document.title,
                    "content": piece.text,
                    "retrieval_text": retrieval_text,
                    "index_version": index_version,
                    "schema_version": schema_version,
                    "build_id": build_id,
                    "section_id": section_id,
                    "parent_section_id": parent_section_id,
                    "order_index": order_index,
                    "metadata": {
                        "chunk_index": index,
                        "source_type": document.source_type,
                        **piece_metadata,
                    },
                    "embedding": embedding,
                }
            )

        pointer_db_chunks: list[Chunk] = []
        zero_embedding = [0.0] * settings.embedding_dimensions
        for index, piece in enumerate(pointer_pieces):
            piece_metadata = dict(piece.metadata)
            raw_section_id = piece_metadata.pop("section_id", None)
            raw_parent_section_id = piece_metadata.pop("parent_section_id", None)
            raw_order_index = piece_metadata.pop("order_index", None)
            section_id = raw_section_id if is_contextual_index else None
            parent_section_id = raw_parent_section_id if is_contextual_index else None
            order_index = raw_order_index if is_contextual_index else None
            piece_metadata["parser"] = document.source_type
            pointer_db_chunks.append(
                Chunk(
                    id=generate_uuid(),
                    tenant_id=document.tenant_id,
                    kb_id=document.kb_id,
                    document_id=document.id,
                    title=document.title,
                    content=piece.text,
                    retrieval_text=None,
                    index_version=index_version,
                    schema_version=schema_version,
                    build_id=build_id,
                    section_id=section_id,
                    parent_section_id=parent_section_id,
                    order_index=order_index,
                    metadata_={
                        "chunk_index": len(searchable_pieces) + index,
                        "source_type": document.source_type,
                        **piece_metadata,
                    },
                    embedding=zero_embedding,
                )
            )

        # Idempotent re-index: remove the previous chunks of this
        # document in this index version first. Without this a retried
        # batch task would hit the
        # ``uq_chunks_document_version_order`` unique constraint and
        # abort with an IntegrityError, leaving the version stuck in
        # ``building``.
        await self.chunk_repository.delete_by_document_id(
            document.id,
            index_version=index_version,
        )
        await self.outbox.emit_document_chunks_deleted(
            tenant_id=document.tenant_id,
            document_id=document.id,
            index_version=index_version,
        )

        if searchable_chunks:
            await self.vector_store.add_chunks(searchable_chunks)
        if pointer_db_chunks:
            await self.chunk_repository.add_many(pointer_db_chunks)

        # ES is a derived index: the projection is announced inside the
        # same PG transaction as the chunk rows, and applied later by
        # the outbox projector. An ES outage can therefore no longer
        # roll back — or silently discard — the authoritative data.
        await self.outbox.emit_chunks_indexed(
            tenant_id=document.tenant_id,
            kb_id=document.kb_id,
            index_version=index_version,
            chunks=searchable_chunks,
        )

        return len(searchable_chunks) + len(pointer_db_chunks)

    async def _ensure_not_building(self, tenant_id: str, kb_id: str) -> None:
        if await self.index_version_repository.get_building(tenant_id, kb_id) is not None:
            raise AppError(
                ErrorCode.SYSTEM_BUSY,
                msg="知识库正在构建新索引，暂时不能修改文档",
                context={"tenant_id": tenant_id, "kb_id": kb_id},
            )

    async def _mark_failed(self, document: Document, error_message: str) -> None:
        await self.document_repository.update_status(
            document,
            status=DocumentStatus.FAILED,
            error_message=error_message,
        )
        await self.db.commit()

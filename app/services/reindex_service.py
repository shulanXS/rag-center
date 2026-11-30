from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.models.document import Document
from app.repositories.document_repository import DocumentRepository
from app.repositories.knowledge_base_repository import KnowledgeBaseRepository
from app.services.chunk_purge_service import purge_document_chunks
from app.tasks.indexing import index_document_task
from app.utils.status import DocumentStatus

logger = get_logger(__name__)


async def queue_document_reindex(
    db: AsyncSession, document: Document, *, reparse: bool = False
) -> None:
    if document.status == DocumentStatus.PROCESSING:
        raise ValueError(f"document is processing: {document.id}")

    prior_status = document.status
    knowledge_base = await KnowledgeBaseRepository(db).get_by_id(document.kb_id)
    if knowledge_base is None:
        raise ValueError(f"knowledge base not found: {document.kb_id}")
    await purge_document_chunks(
        db,
        document.id,
        index_version=knowledge_base.active_index_version,
    )
    await DocumentRepository(db).update_status(
        document,
        status=DocumentStatus.PROCESSING,
        error_message=None,
    )
    if reparse:
        document.content = ""
        await db.flush()
    await db.commit()
    index_document_task.delay(document.id, reparse=reparse)
    logger.info(
        "BUSINESS_NODE | queue_document_reindex | document_id=%s | kb_id=%s | prior_status=%s",
        document.id,
        document.kb_id,
        prior_status,
    )

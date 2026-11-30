"""Persistence helpers for the transactional outbox."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.outbox_event import OutboxEvent
from app.utils.id_generator import generate_uuid


class OutboxEventRepository:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def create(self, event: OutboxEvent) -> OutboxEvent:
        self.db.add(event)
        await self.db.flush()
        return event

    async def enqueue(
        self,
        *,
        aggregate_type: str,
        aggregate_id: str,
        event_type: str,
        payload: dict | None = None,
    ) -> OutboxEvent:
        """Append one event to the outbox.

        The caller is responsible for committing the surrounding
        transaction. The event becomes visible to the projector only
        after that commit — which is exactly the guarantee we want:
        an event never describes a change that was rolled back.
        """
        return await self.create(
            OutboxEvent(
                id=generate_uuid(),
                aggregate_type=aggregate_type,
                aggregate_id=aggregate_id,
                event_type=event_type,
                payload=payload or {},
            )
        )

    async def list_unprocessed(self, *, limit: int = 100) -> list[OutboxEvent]:
        stmt = (
            select(OutboxEvent)
            .where(OutboxEvent.processed_at.is_(None))
            .order_by(OutboxEvent.created_at.asc(), OutboxEvent.id.asc())
            .limit(limit)
        )
        result = await self.db.scalars(stmt)
        return list(result.all())

    async def mark_processed(self, event: OutboxEvent) -> None:
        event.processed_at = datetime.now(UTC)
        event.last_error = None
        await self.db.flush()

    async def mark_failed(self, event: OutboxEvent, *, error: str) -> None:
        event.attempts += 1
        event.last_error = error[:2000]
        await self.db.flush()

    async def count_unprocessed(self) -> int:
        stmt = select(OutboxEvent.id).where(OutboxEvent.processed_at.is_(None))
        result = await self.db.scalars(stmt)
        return len(list(result.all()))

    async def delete_processed_before(self, *, cutoff: datetime) -> int:
        stmt = delete(OutboxEvent).where(
            OutboxEvent.processed_at.is_not(None),
            OutboxEvent.processed_at < cutoff,
        )
        result = await self.db.execute(stmt)
        await self.db.flush()
        return int(result.rowcount or 0)


__all__ = ["OutboxEventRepository"]

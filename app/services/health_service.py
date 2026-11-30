"""Liveness and readiness probes.

The service exposes two distinct probes:

``/health/live``
    Liveness. Answers "is this process still running?" It never
    touches a dependency, so a database outage cannot cause the
    orchestrator to kill a perfectly healthy API process.

``/health/ready``
    Readiness. Answers "can this process serve traffic?" It checks the
    three dependencies the request path actually needs — PostgreSQL,
    Elasticsearch and Redis — and additionally reports whether the
    derived ES index has caught up with the PG source of truth.

Keeping the two apart matters: an overloaded or briefly unavailable
dependency should stop *traffic* from arriving, not restart the
process.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from time import perf_counter

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.repositories.outbox_event_repository import OutboxEventRepository

logger = get_logger(__name__)


@dataclass(slots=True)
class DependencyStatus:
    """The state of one dependency."""

    name: str
    ok: bool
    detail: str = ""
    latency_ms: float = 0.0

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "ok": self.ok,
            "detail": self.detail,
            "latency_ms": round(self.latency_ms, 2),
        }


@dataclass(slots=True)
class HealthReport:
    """The aggregated health of the service."""

    ready: bool
    dependencies: list[DependencyStatus] = field(default_factory=list)
    #: Number of outbox events that have not been projected to ES yet.
    pending_projection: int = 0

    def to_dict(self) -> dict:
        return {
            "status": "ok" if self.ready else "degraded",
            "ready": self.ready,
            "dependencies": [item.to_dict() for item in self.dependencies],
            "pending_projection": self.pending_projection,
        }


class HealthService:
    """Checks the dependencies of the request path."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db
        self.outbox_repository = OutboxEventRepository(db)

    async def check(self) -> HealthReport:
        statuses = [
            await self._check_database(),
            await self._check_elasticsearch(),
            await self._check_redis(),
        ]
        pending = 0
        try:
            pending = await self.outbox_repository.count_unprocessed()
        except Exception:
            logger.exception("HEALTH_OUTBOX_COUNT_FAILED")
        return HealthReport(
            ready=all(item.ok for item in statuses),
            dependencies=statuses,
            pending_projection=pending,
        )

    # ------------------------------------------------------------------
    # Individual checks
    # ------------------------------------------------------------------

    async def _check_database(self) -> DependencyStatus:
        started = perf_counter()
        try:
            await self.db.execute(text("SELECT 1"))
            return DependencyStatus(
                name="postgresql",
                ok=True,
                detail="ok",
                latency_ms=(perf_counter() - started) * 1000,
            )
        except Exception as exc:  # noqa: BLE001 - a probe must report, not raise
            logger.warning("HEALTH_DATABASE_FAILED | error=%s", str(exc))
            return DependencyStatus(
                name="postgresql",
                ok=False,
                detail=str(exc)[:200],
                latency_ms=(perf_counter() - started) * 1000,
            )

    async def _check_elasticsearch(self) -> DependencyStatus:
        started = perf_counter()
        if settings.keyword_search_provider != "elasticsearch":
            return DependencyStatus(
                name="elasticsearch",
                ok=True,
                detail="not configured",
                latency_ms=(perf_counter() - started) * 1000,
            )
        try:
            async with httpx.AsyncClient(
                timeout=settings.elasticsearch_timeout_seconds, trust_env=False
            ) as client:
                response = await client.get(
                    f"{settings.elasticsearch_url.rstrip('/')}/_cluster/health"
                )
                response.raise_for_status()
            return DependencyStatus(
                name="elasticsearch",
                ok=True,
                detail="ok",
                latency_ms=(perf_counter() - started) * 1000,
            )
        except Exception as exc:  # noqa: BLE001 - a probe must report, not raise
            logger.warning("HEALTH_ELASTICSEARCH_FAILED | error=%s", str(exc))
            return DependencyStatus(
                name="elasticsearch",
                ok=False,
                detail=str(exc)[:200],
                latency_ms=(perf_counter() - started) * 1000,
            )

    async def _check_redis(self) -> DependencyStatus:
        started = perf_counter()
        try:
            import redis.asyncio as redis

            client = redis.from_url(settings.celery_broker_url)
            try:
                await client.ping()
            finally:
                await client.aclose()
            return DependencyStatus(
                name="redis",
                ok=True,
                detail="ok",
                latency_ms=(perf_counter() - started) * 1000,
            )
        except Exception as exc:  # noqa: BLE001 - a probe must report, not raise
            logger.warning("HEALTH_REDIS_FAILED | error=%s", str(exc))
            return DependencyStatus(
                name="redis",
                ok=False,
                detail=str(exc)[:200],
                latency_ms=(perf_counter() - started) * 1000,
            )


__all__ = ["DependencyStatus", "HealthReport", "HealthService"]

"""Celery application configuration.

Two things matter here:

**Reliability.** The indexing tasks are long-running and must survive a
worker crash. ``task_acks_late`` acknowledges a message only *after* it
ran, and ``task_reject_on_worker_lost`` returns the message to the
broker when the worker dies mid-task. Without those two settings a
worker crash silently dropped a batch, and the knowledge base stayed
stuck in ``building`` forever.

**Queue isolation.** Research and indexing have very different latency
profiles. Research runs a multi-round LLM pipeline with a 180-second
limit; indexing runs a batch of documents. Sharing one queue let a
long research job starve the indexing workers (and vice versa). The
tasks are therefore routed to three dedicated queues:

* ``celery.indexing``     — document and knowledge-base indexing
* ``celery.research``     — the Research pipeline
* ``celery.maintenance``  — outbox projection, stale-build reaping, cleanup

Each queue needs its own worker; see the README for the start commands.
"""

from celery import Celery
from celery.schedules import crontab

from app.core.config import settings

celery_app = Celery(
    "rag_center",
    broker=settings.celery_broker_url,
    backend=settings.celery_result_backend,
)

# ---------------------------------------------------------------------------
# Queue names
# ---------------------------------------------------------------------------
QUEUE_INDEXING = "celery.indexing"
QUEUE_RESEARCH = "celery.research"
QUEUE_MAINTENANCE = "celery.maintenance"

celery_app.conf.update(
    task_track_started=True,
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    # --- Reliability -----------------------------------------------------
    # Acknowledge a task only after it has finished. If the worker dies
    # mid-task the message is redelivered instead of being lost, which
    # is what keeps a failed build from stranding a knowledge base.
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    # A long task must not be prefetched by a worker that then blocks
    # the queue: one task at a time per worker keeps the latency of a
    # single request predictable.
    worker_prefetch_multiplier=1,
    # Global safety net. The per-task limits are tighter; this only
    # catches a task that hangs without ever returning.
    task_time_limit=settings.celery_task_time_limit,
    task_soft_time_limit=settings.celery_task_soft_time_limit,
    # Redeliver a task that was rejected, but do not retry forever:
    # a poison message must not block the queue indefinitely.
    task_default_retry_delay=30,
    broker_connection_retry_on_startup=True,
    imports=[
        "app.tasks.indexing",
        "app.tasks.research",
        "app.tasks.cleanup",
        "app.tasks.maintenance",
    ],
)

# ---------------------------------------------------------------------------
# Queue routing
# ---------------------------------------------------------------------------
celery_app.conf.task_routes = {
    "app.tasks.indexing.index_document_task": {"queue": QUEUE_INDEXING},
    "app.tasks.indexing.index_kb_batch_task": {"queue": QUEUE_INDEXING},
    "app.tasks.indexing.finalize_index_version_task": {"queue": QUEUE_INDEXING},
    "app.tasks.research.submit_research_task": {"queue": QUEUE_RESEARCH},
    "app.tasks.maintenance.project_outbox_events": {"queue": QUEUE_MAINTENANCE},
    "app.tasks.maintenance.purge_processed_outbox_events": {
        "queue": QUEUE_MAINTENANCE
    },
    "app.tasks.maintenance.reap_stale_index_versions": {"queue": QUEUE_MAINTENANCE},
    "app.tasks.cleanup.purge_expired_documents": {"queue": QUEUE_MAINTENANCE},
}

# Everything that is not explicitly routed still lands on the indexing
# queue, which is the historical default.
celery_app.conf.task_default_queue = QUEUE_INDEXING

# ---------------------------------------------------------------------------
# Beat schedule
# ---------------------------------------------------------------------------
# The outbox projector runs frequently: it is what keeps the derived
# Elasticsearch index in step with PostgreSQL. The stale-build reaper
# runs hourly so a crashed build is recovered within the hour instead
# of staying stuck until someone notices.
celery_app.conf.beat_schedule = {
    "project-outbox-events": {
        "task": "app.tasks.maintenance.project_outbox_events",
        # Every minute.
        "schedule": 60.0,
    },
    "reap-stale-index-versions": {
        "task": "app.tasks.maintenance.reap_stale_index_versions",
        # Hourly.
        "schedule": crontab(minute=17),
    },
    "purge-processed-outbox-events": {
        "task": "app.tasks.maintenance.purge_processed_outbox_events",
        # Daily, off the hour so it does not pile onto the other jobs.
        "schedule": crontab(hour=4, minute=23),
    },
    # Daily retention sweep at 03:00 UTC. Disabled when retention is 0
    # (the task itself no-ops), so it is safe to leave enabled here.
    "purge-expired-documents-daily": {
        "task": "app.tasks.cleanup.purge_expired_documents",
        # 03:00 UTC every day
        "schedule": crontab(hour=3, minute=0),
    },
}

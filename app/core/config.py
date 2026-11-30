from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = PROJECT_ROOT / ".env"

#: The placeholders the environment template ships with. A value that
#: still contains one of them was never filled in by the operator.
_PLACEHOLDER_MARKERS = ("YOUR_", "your_", "your-", "<", "{{")


def is_placeholder(value: str) -> bool:
    """True when ``value`` still carries an unfilled template marker."""
    return any(marker in value for marker in _PLACEHOLDER_MARKERS)


class Settings(BaseSettings):
    app_env: str = "local"
    database_url: str = "postgresql+psycopg://postgres:postgres@localhost:5432/rag_center"

    model_base_url: str = "https://api.openai.com/v1"
    model_api_key: str = "your-api-key"
    embedding_model: str = "text-embedding-3-small"
    embedding_dimensions: int = 1536
    embedding_batch_size: int = Field(default=10, ge=1, le=100)

    llm_provider: str = "openai_compatible"
    llm_base_url: str = "https://api.deepseek.com/v1"
    llm_api_key: str = "your-deepseek-api-key"
    llm_model: str = "deepseek-v4-flash"
    llm_strong_model: str = "deepseek-v4-pro"
    llm_timeout_seconds: int = Field(default=60, ge=1)

    vector_store: str = "pgvector"
    keyword_search_provider: str = "elasticsearch"
    elasticsearch_url: str = "http://localhost:9200"
    elasticsearch_index: str = "rag_chunks"
    elasticsearch_timeout_seconds: int = Field(default=30, ge=1)

    external_http_max_connections: int = Field(default=100, ge=1)
    external_http_max_keepalive_connections: int = Field(default=20, ge=0)
    external_http_keepalive_expiry_seconds: float = Field(default=30.0, ge=0)

    retrieval_mode: str = "hybrid"
    # Retrieval always uses RRF with FIXED_RRF_K; the candidate widths and
    # the two stage policies come from the tier
    # (``app/core/rag/tiers.py``). The former ``hybrid_fusion`` /
    # ``hybrid_rrf_k`` / ``hybrid_top_n`` settings are gone: the fusion
    # strategy and the RRF constant are hard-wired to the single
    # implementation in ``app/core/rag/fusion.py``.
    hybrid_vector_top_k: int = Field(default=20, ge=1, le=50)
    hybrid_bm25_top_k: int = Field(default=20, ge=1, le=50)

    chunk_size: int = Field(default=800, ge=100)
    chunk_overlap: int = Field(default=100, ge=0)
    table_max_rows_per_chunk: int = Field(default=10, ge=1, le=100)
    top_k: int = Field(default=5, ge=1, le=50)
    multi_kb_max: int = Field(default=5, ge=1, le=10)
    query_max_length: int = Field(default=2000, ge=1, le=10000)

    # ---- resource limits --------------------------------------------------
    # These used to be fields of a tenant's purchased plan. They are
    # deployment limits: they protect Redis, the model providers and the
    # worker, not a billing relationship, so they live in the deployment
    # settings.
    retrieve_qps: int = Field(default=20, ge=1)
    retrieve_daily_limit: int = Field(default=100000, ge=1)
    max_kb: int = Field(default=20, ge=1)
    max_documents_per_kb: int = Field(default=50000, ge=1)
    max_processing_documents: int = Field(default=200, ge=1)

    rerank_enabled: bool = False
    rerank_base_url: str = ""
    rerank_api_key: str = ""
    rerank_model: str = "qwen3-rerank"
    rerank_timeout_seconds: int = Field(default=15, ge=1)

    @property
    def rerank_configured(self) -> bool:
        """True when the rerank provider has a usable endpoint.

        ``rerank_enabled`` says whether the deployment *wants* the
        rerank; this says whether it *can* perform one. A deployment
        that enables the rerank but leaves the endpoint at the
        template placeholder cannot succeed, and the failure surfaces
        as an opaque TLS hostname error deep inside the retrieval
        wave instead of a configuration problem.
        """
        if not self.rerank_base_url:
            return False
        return not is_placeholder(self.rerank_base_url)

    #: Whether the deployment may build an evidence pack. The
    #: ``quality`` tier declares the stage; this switch says whether
    #: this deployment is allowed to run it. It mirrors
    #: ``query_rewrite_enabled`` and ``rerank_enabled``: a stage the
    #: tier declares ``on`` still cannot run when the deployment has
    #: not enabled it.
    evidence_enabled: bool = False
    evidence_timeout_seconds: int = Field(default=15, ge=1)

    log_level: str = "INFO"
    log_dir: str = "logs"
    log_max_bytes: int = 20 * 1024 * 1024
    log_backup_count: int = 5
    log_error_max_bytes: int = 20 * 1024 * 1024
    log_error_backup_count: int = 10
    log_daily_backup_count: int = 14
    log_body_max_chars: int = 4000
    log_llm_max_chars: int = 8000
    log_request_body: bool = True
    log_response_body: bool = True

    auth_enabled: bool = True

    celery_broker_url: str = "redis://localhost:6379/0"
    celery_result_backend: str = "redis://localhost:6379/1"
    # 宿主 Redis 端口，供 docker-compose 映射使用；需与上面两个 URL 的端口一致
    redis_port: int = 6379

    query_rewrite_enabled: bool = False
    query_rewrite_timeout_ms: int = Field(default=2000, ge=100)

    langfuse_enabled: bool = False
    langfuse_host: str = "http://localhost:3000"
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""

    document_storage_path: str = "data/uploads"
    document_max_size_mb: int = Field(default=20, ge=1, le=200)
    # 32-byte Fernet key, base64-encoded (e.g. output of
    # ``python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"``).
    # When empty, the encryption layer falls back to a deterministic
    # key derived from ``auth_enabled`` state — see EncryptedFileStorage.
    document_encryption_key: str = ""
    # 0 means "never expire uploaded files". Otherwise files older than
    # N days are purged by the Celery Beat task.
    document_retention_days: int = Field(default=0, ge=0, le=3650)

    # ------------------------------------------------------------------------
    # Index build state machine
    # ------------------------------------------------------------------------
    # Number of documents per Celery batch task during a rebuild.
    index_build_batch_size: int = Field(default=25, ge=1, le=500)
    # A version that has been ``building`` for longer than this many
    # minutes is considered orphaned and is reaped by the maintenance
    # task. This guarantees a failed build can never permanently lock
    # a knowledge base.
    index_build_stale_minutes: int = Field(default=60, ge=1, le=10080)
    # How many outbox events a single projection run may consume.
    outbox_projection_batch_size: int = Field(default=200, ge=1, le=10000)
    # Retain processed outbox rows this long for audit purposes.
    outbox_retention_hours: int = Field(default=72, ge=1, le=8760)

    # ------------------------------------------------------------------------
    # Database connection pool
    #
    # The same values are applied to the synchronous engine (used by
    # Alembic and the legacy scripts) and to the async engine (used by
    # the API and the Celery workers), so both pools behave the same.
    # ------------------------------------------------------------------------
    db_pool_size: int = Field(default=10, ge=1, le=200)
    db_max_overflow: int = Field(default=20, ge=0, le=200)
    db_pool_timeout_seconds: int = Field(default=30, ge=1, le=600)
    # Recycle connections before the server-side idle timeout kills
    # them, which otherwise surfaces as sporadic "server closed the
    # connection unexpectedly" errors under load.
    db_pool_recycle_seconds: int = Field(default=1800, ge=60, le=86400)
    # Validate a connection before handing it out, so a connection
    # dropped by the server or a proxy is detected immediately.
    db_pool_pre_ping: bool = True
    db_echo: bool = False

    # ------------------------------------------------------------------------
    # Celery task limits
    #
    # The global limits are a safety net for a task that hangs. The
    # per-task limits in ``app/tasks`` are tighter and are the ones
    # that actually bound the latency of a request.
    # ------------------------------------------------------------------------
    celery_task_time_limit: int = Field(default=1800, ge=60, le=86400)
    celery_task_soft_time_limit: int = Field(default=1500, ge=30, le=86400)

    model_config = SettingsConfigDict(env_file=str(ENV_FILE), env_file_encoding="utf-8")


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()

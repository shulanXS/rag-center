from typing import Any

from pydantic import BaseModel


class AuthLimits(BaseModel):
    """The deployment's resource limits, as the client must show them.

    They used to be the fields of a purchased plan; the client rendered
    them as "your plan allows …". They are deployment limits now, and
    the same for every caller.
    """

    retrieve_qps: int
    retrieve_daily: int
    max_kb: int
    max_kb_per_retrieve: int
    max_documents_per_kb: int
    max_processing_documents: int


class AuthUsage(BaseModel):
    kb_count: int
    retrieve_daily: int


class TierDescriptor(BaseModel):
    """The description of one retrieve tier.

    The tier's parameters used to be mirrored by hand in the frontend
    (``frontend/src/utils/tenantPlan.ts``). The mirror was a promise
    that someone would forget to keep: the server could change a tier
    and the UI would keep describing the old one. The descriptor is
    produced by the server from the **same** declaration the compiler
    reads, so the two cannot disagree.

    ``params`` is the human-readable form (the lines the debug console
    shows) and ``config`` the machine-readable one.
    """

    label: str
    description: str
    params: list[str]
    config: dict[str, Any]


class AuthMeData(BaseModel):
    tenant_id: str
    tenant_name: str
    key_prefix: str | None = None
    key_name: str | None = None
    limits: AuthLimits
    usage: AuthUsage
    #: The tiers the caller may use. All three are always available: a
    #: tier is a strategy, not a purchase.
    tiers: dict[str, TierDescriptor] = {}

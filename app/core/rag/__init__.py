"""The RAG kernel.

This package is the **only** place where the retrieval pipeline lives.
It knows nothing about HTTP, Celery or the outward schemas: everything it
needs is expressed by a :class:`~app.core.rag.spec.RunSpec` and the
kernel's own request, and everything it produces is expressed by its own
models.

The layering is:

``tiers``      — the three tiers, one declaration each. The only place
                 that says what a tier *is*.
``gate``       — the zero-cost confidence gates that decide whether an
                 ``adaptive`` stage runs.
``contracts``  — the constants of the *flow* (the Research name, the one
                 RRF constant), not of a tier.
``spec``       — the compiler that turns a request + a tier into one
                 :class:`RunSpec`. The single source of truth for "what
                 does this run look like".
``candidate``  — the one and only candidate type.
``config``     — the *technical* configuration of a run (the fields that
                 are actually consumed).
``models``     — the plan model, the scope and the kernel's records.
``plan``       — the plan compiler.
``slots``      — the slot materialisation.
``fusion``     — the single fusion implementation.
``budget``     — the LLM budget ledger.
``scope``      — the tenant → knowledge base → index version resolver.
``pass_service`` — one deterministic retrieval pass.
``kernel``     — the one execution pipeline.
``evidence``   — the one evidence builder.
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "2.0.0"

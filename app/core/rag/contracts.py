"""The product-level constant of the retrieval flows.

Everything about *how* retrieval behaves lives in
:mod:`app.core.rag.tiers` — one declaration per tier, read by the
compiler, the API and the frontend. This module is only what is left
that is a constant of the *flow* rather than of a tier:

* the Research flow's own name, which the response reports and which
  the client uses to key the descriptor map;
* the one RRF constant of the product.

The Research flow no longer declares its own retrieval contract: it
runs the ``quality`` tier's configuration and adds the planner, the
decider and the multi-round loop on top. Its round and candidate bounds
are properties of the *loop*, so they live in
:mod:`app.services.research_limits`, not here.
"""

from __future__ import annotations

#: The name the Research flow is published under. It is not a tier: a
#: client must not be able to select it as one.
TASK_RESEARCH = "research"

#: The one RRF constant of the product. Two runs of the same query must
#: fuse identically, so this is not request-configurable.
FIXED_RRF_K = 60


__all__ = [
    "FIXED_RRF_K",
    "TASK_RESEARCH",
]

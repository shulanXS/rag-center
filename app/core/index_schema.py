"""Index schema (format) versus build generation.

Until now a single column, ``index_version``, carried three different
meanings at once:

1. the **index format** ("v1" = the legacy, non-contextual schema),
2. the **build generation** (which rebuild of the knowledge base this
   is), and
3. the **activation pointer** (which generation is currently live).

Mixing them made every "is this the legacy format?" check a string
comparison against the generation name — which silently breaks as soon
as a build generation happens to be called ``v1``.

The model is now orthogonal:

* ``schema_version`` — the *format* of the index (``v1`` / ``v2``).
* ``index_version`` — the *build generation* (a monotonic counter such
  as ``v3``).
* ``build_id`` — the *identity* of one build (a UUID), stable across
  every row that belongs to it.

Everything in the codebase that needs to know "does this chunk have
sections, retrieval text and graph relations?" asks this module
instead of comparing version strings.
"""

from __future__ import annotations

from typing import Any

#: The format new builds use.
CURRENT_INDEX_SCHEMA = "v2"

#: The legacy format: no section ids, no ``retrieval_text``, no
#: contextual graph/context expansion.
LEGACY_INDEX_SCHEMA = "v1"

#: Every format the code knows about.
KNOWN_INDEX_SCHEMAS = frozenset({LEGACY_INDEX_SCHEMA, CURRENT_INDEX_SCHEMA})


def is_contextual_schema(schema_version: str | None) -> bool:
    """True when ``schema_version`` describes a contextual index.

    A contextual index carries section ids, ``retrieval_text`` and the
    graph/context expansion structures. The legacy schema does not.

    Unknown or missing values are treated as contextual because that is
    the format every new build uses; the legacy format has to be
    opted into explicitly.
    """
    if not schema_version:
        return True
    return schema_version != LEGACY_INDEX_SCHEMA


def schema_for_index_version(index_version: str | None) -> str:
    """Best-effort mapping from a build generation name to its schema.

    The authoritative source is the ``schema_version`` column of the
    index version row. This helper exists for the call sites that only
    have the generation name (e.g. an ES document or a chunk payload
    that predates the split).

    Historically the generation name doubled as the format marker, so
    ``v1`` still means the legacy format. Every other generation means
    the current format.
    """
    if not index_version:
        return CURRENT_INDEX_SCHEMA
    if index_version == LEGACY_INDEX_SCHEMA:
        return LEGACY_INDEX_SCHEMA
    return CURRENT_INDEX_SCHEMA


def normalize_schema_version(schema_version: str | None) -> str:
    """Coerce a stored schema value to a known schema."""
    value = (schema_version or "").strip()
    if value in KNOWN_INDEX_SCHEMAS:
        return value
    return CURRENT_INDEX_SCHEMA


def resolve_schema(payload: dict | Any | None) -> str:
    """Resolve the schema of a chunk-shaped payload.

    The authoritative value is the ``schema_version`` field. Rows that
    predate the split do not have it, so the build generation name is
    used as a fallback.
    """
    if payload is None:
        return CURRENT_INDEX_SCHEMA
    if isinstance(payload, dict):
        explicit = payload.get("schema_version")
        if explicit:
            return normalize_schema_version(str(explicit))
        return schema_for_index_version(payload.get("index_version"))
    explicit = getattr(payload, "metadata", None) or {}
    explicit = explicit.get("schema_version")
    if explicit:
        return normalize_schema_version(str(explicit))
    return schema_for_index_version(getattr(payload, "index_version", None))


def is_contextual_payload(payload: dict | Any | None) -> bool:
    """True when the chunk payload belongs to a contextual index."""
    return is_contextual_schema(resolve_schema(payload))


__all__ = [
    "CURRENT_INDEX_SCHEMA",
    "KNOWN_INDEX_SCHEMAS",
    "LEGACY_INDEX_SCHEMA",
    "is_contextual_payload",
    "is_contextual_schema",
    "normalize_schema_version",
    "resolve_schema",
    "schema_for_index_version",
]

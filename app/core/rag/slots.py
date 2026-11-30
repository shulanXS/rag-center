"""Slot materialisation and value verification.

This module is the heart of the fix for the "the answer stage never
retrieves" defect.

The answer stage of a dependent question ("what is the hotel ceiling
for a first-tier city for a T2 employee?") needs a value that is only
known **after** the premise stage has been retrieved and confirmed.
At planning time that value does not exist, so the planner could only
emit an empty query — and the executor then skipped the whole stage.

The kernel solves this with a *slot*: the planner writes a query
**template** that contains a ``{slot}`` placeholder and declares which
aspects fill it. At runtime the decider returns the confirmed value of
each aspect, and the kernel materialises the template.

The value is not trusted. It must be found **literally** in the body of
one of the aspect's own core evidence candidates. A value that cannot
be verified is discarded: the slot stays unresolved, the stage that
needs it is skipped, and the run records an error. Guessing a job
grade from a job title is exactly what the prompt used to forbid — it is
now a structural impossibility rather than a prompt instruction.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.core.rag.candidate import Candidate

#: Matches a ``{slot_name}`` placeholder in a query template.
_SLOT_PATTERN = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


@dataclass(slots=True)
class SlotResolution:
    """The outcome of materialising one stage's templates."""

    #: The materialised queries, keyed by their query id.
    queries: dict[str, str] = field(default_factory=dict)
    #: The verified slot values.
    values: dict[str, str] = field(default_factory=dict)
    #: The slots that could not be resolved (and why).
    unresolved: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.unresolved


def extract_slots(template: str) -> list[str]:
    """The slot names a template depends on."""
    return list(dict.fromkeys(_SLOT_PATTERN.findall(template)))


def verify_value(
    value: str,
    *,
    candidates: list[Candidate],
) -> bool:
    """True when ``value`` occurs literally in one of the candidates.

    The candidates must be the *core* evidence candidates of the
    aspect the value belongs to — a value that only occurs in an
    unrelated candidate does not verify the aspect.
    """
    needle = value.strip()
    if not needle:
        return False
    for candidate in candidates:
        haystack = candidate.evidence_text()
        if haystack and needle in haystack:
            return True
    return False


def resolve_slots(
    *,
    templates: list[tuple[str, str, dict[str, list[str]]]],
    resolved_values: dict[str, str],
    evidence_by_aspect: dict[str, list[Candidate]],
) -> SlotResolution:
    """Materialise the query templates of one stage.

    ``templates`` is a list of ``(query_id, template, slots)`` triples;
    ``slots`` maps a slot name to the aspect ids that fill it.

    A slot is filled with the *first* verified value among its aspects:
    the decider may resolve several aspects, and the value of any one
    of them that is literally present in its own core evidence is
    acceptable. A slot whose aspects all fail verification stays
    unresolved, and the stage that needs it does not run.
    """
    resolution = SlotResolution()
    for query_id, template, slots in templates:
        rendered = template
        failed = False
        for slot_name, aspect_ids in (slots or {}).items():
            value = _pick_value(
                slot_name,
                aspect_ids,
                resolved_values=resolved_values,
                evidence_by_aspect=evidence_by_aspect,
            )
            if value is None:
                resolution.unresolved[slot_name] = (
                    f"槽位 {slot_name} 的取值无法在证据正文中核验"
                )
                failed = True
                break
            resolution.values[slot_name] = value
            rendered = rendered.replace("{" + slot_name + "}", value)
        if failed:
            continue
        if "{" in rendered:
            # A template with an undeclared placeholder is not
            # executable: the planner declared the slot but did not say
            # which aspect fills it.
            missing = extract_slots(rendered)
            for slot_name in missing:
                resolution.unresolved.setdefault(
                    slot_name,
                    f"槽位 {slot_name} 没有声明填充它的要点",
                )
            continue
        resolution.queries[query_id] = rendered
    return resolution


def _pick_value(
    slot_name: str,
    aspect_ids: list[str],
    *,
    resolved_values: dict[str, str],
    evidence_by_aspect: dict[str, list[Candidate]],
) -> str | None:
    for aspect_id in aspect_ids:
        value = (resolved_values.get(aspect_id) or "").strip()
        if not value:
            continue
        candidates = evidence_by_aspect.get(aspect_id) or []
        if not candidates:
            continue
        if verify_value(value, candidates=candidates):
            return value
    return None


__all__ = [
    "SlotResolution",
    "extract_slots",
    "resolve_slots",
    "verify_value",
]

"""The LLM budget ledger.

The budget used to be enforced by ``ResearchService._reserve_llm_call``,
which **raised** ``RuntimeError`` when the budget was exhausted. That
exception was not an ``AppError``, so it escaped the Research flow and
hard-failed the Celery task: a five-stage plan needed five decider
calls, the fifth one hit the cap of four, and the whole run died —
including the answer stage that had already been paid for.

:class:`BudgetLedger` never raises. A stage that cannot be paid for is
*skipped* and the run continues in a degraded mode. The finalizer has
its own reserved slot, so the answer is always produced (or degrades
explicitly), never silently lost.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(slots=True)
class BudgetLedger:
    """A per-stage LLM call ledger.

    The budget is allocated **per stage** rather than being one global
    pool that every stage competes for: the finalizer must never be
    starved by the deciders.
    """

    #: stage name -> how many calls that stage may make.
    limits: dict[str, int] = field(default_factory=dict)
    #: stage name -> how many calls that stage already made.
    used: dict[str, int] = field(default_factory=dict)
    #: Whether the run is already degraded by an exhausted budget.
    exhausted: bool = False

    @classmethod
    def from_limits(cls, limits: dict[str, int]) -> BudgetLedger:
        return cls(limits=dict(limits))

    def limit_for(self, stage: str) -> int:
        return int(self.limits.get(stage, 0))

    def used_for(self, stage: str) -> int:
        return int(self.used.get(stage, 0))

    def remaining(self, stage: str) -> int:
        return max(0, self.limit_for(stage) - self.used_for(stage))

    def can_reserve(self, stage: str) -> bool:
        """True when ``stage`` may make another call."""
        if self.limit_for(stage) <= 0:
            return False
        return self.used_for(stage) < self.limit_for(stage)

    def try_reserve(self, stage: str) -> bool:
        """Reserve one call for ``stage``.

        Returns ``False`` — instead of raising — when the budget for
        that stage is used up. The caller degrades the stage instead of
        aborting the whole run.
        """
        if not self.can_reserve(stage):
            self.exhausted = True
            return False
        self.used[stage] = self.used_for(stage) + 1
        return True

    def snapshot(self) -> dict[str, int]:
        return dict(self.used)

    @property
    def total_calls(self) -> int:
        return sum(self.used.values())


__all__ = ["BudgetLedger"]

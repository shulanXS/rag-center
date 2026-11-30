MAX_INITIAL_QUERIES = 3
MAX_SUPPLEMENT_QUERIES = 2
# The number of retrieval rounds a single run may perform. The
# declarative plan can declare up to three stages (see
# ``MAX_RESEARCH_DECIDER_CALLS``), and one supplement round may follow
# them, so the hard bound is four.
#
# Historically this was 2 (a two-stage dependent plan plus a
# supplement) and later 3 (a two-stage dependent plan, one more
# dependency step, and a supplement).
MAX_RESEARCH_ROUNDS = 4
MAX_RESEARCH_CANDIDATES = 24
MAX_FINAL_EVIDENCE_ITEMS = 10
MAX_QUERY_CHARS = 300
MAX_ASPECTS = 5
MAX_CANDIDATE_TEXT_CHARS = 1600
MAX_LLM_INPUT_CHARS = 40000
DEFAULT_RESEARCH_TIMEOUT_SECONDS = 90

# ---------------------------------------------------------------------------
# LLM budget
#
# The budget is allocated **per stage** rather than being a single
# global pool that every stage competes for.
#
# The previous design used one global counter with
# ``MAX_RESEARCH_LLM_CALLS = 3``. The dependent flow needs
# planner(1) + premise decider(1) + answer decider(1) + finalizer(1) = 4
# calls, so the finalizer was skipped and ``answer`` was always
# ``None``. The decider stages consumed the whole global budget
# before the finalizer ever got a chance to run.
#
# With a per-stage quota the finalizer has its own reserved slot and
# is therefore always executed.
# ---------------------------------------------------------------------------

#: Maximum number of LLM calls each stage may make.
RESEARCH_LLM_STAGE_BUDGETS: dict[str, int] = {
    # The planner produces the decomposition and the initial queries.
    "planner": 1,
    # The decider runs once per plan stage. The value below covers the
    # standard two-stage dependent plan; a deeper plan (A→B→C) raises
    # its own budget at runtime — see
    # ``ResearchService._decider_budget_for``.
    "decider": 2,
    # The finalizer turns the evidence pack into the final answer. It
    # is reserved and must always run.
    "finalizer": 1,
}

#: The total number of LLM calls the whole research run may make.
MAX_RESEARCH_LLM_CALLS = sum(RESEARCH_LLM_STAGE_BUDGETS.values())

#: The decider budget is derived from the plan depth, but never exceeds
#: this value: a deeper plan must not be able to spend an unbounded
#: number of LLM calls.
MAX_RESEARCH_DECIDER_CALLS = 4

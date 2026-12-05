"""Export synthetic first-hop labels and date/role scopes from the dedicated pilot."""

import argparse
import asyncio
import json
from datetime import timedelta
from pathlib import Path

from app.policy.evaluation import CASES, ROLES, fixtures
from app.policy.storage import sections, transaction


async def export(output):
    registry, boundary = await fixtures()
    names = {str(revision): alias for alias, revision in registry.items()}
    cases = json.loads(CASES.read_text()) + json.loads(
        CASES.with_name("policy_acceptance_v2.json").read_text()
    )
    corpus, questions = {}, []
    async with transaction() as db:
        for case in cases:
            day = boundary if case["day"] == "boundary" else boundary - timedelta(days=1)
            visible = await sections(
                db, ROLES[case["role"]], day, revision_ids=list(registry.values())
            )
            allowed = []
            for row in visible:
                ident = names[str(row["revision_id"])] + "/" + row["section_id"]
                allowed.append(ident)
                corpus[ident] = {"id": ident, "name": row["title"], "content": row["content"]}
            gold = [g for g in case["evidence"] if not g.startswith("hr/")]
            if not set(gold) <= set(allowed):
                raise ValueError("Gold clauses fall outside allowed scope")
            query = " ".join(t for t in (case["question"], case["grade"]) if t)
            questions.append(
                {
                    "id": case["id"],
                    "query": query,
                    "gold": gold,
                    "allowed": allowed,
                    "decision": case["kind"],
                    "primary_statute": gold[0].split("/")[0] if gold else "no_gold",
                }
            )
    output.write_text(
        json.dumps({"docs": list(corpus.values()), "questions": questions}, ensure_ascii=False)
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", type=Path)
    asyncio.run(export(p.parse_args().output))

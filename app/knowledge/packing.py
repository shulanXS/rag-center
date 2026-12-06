"""Select complete, citable spans from the authorized candidate set."""

import json
import re
import sqlite3
from contextlib import closing
from itertools import zip_longest

from . import service


def table_context(spans):
    """Connect Markdown rows to their original header using source line numbers."""
    by_source = {}
    for i, (_, cite) in enumerate(spans):
        if cite["line"] is not None:
            key = (cite["document"], cite["revision"])
            by_source.setdefault(key, {})[cite["line"]] = i
    headers, dividers = {}, set()
    for source in by_source.values():
        header = previous = None
        for line, i in sorted(source.items()):
            text = spans[i][1]["quote"].strip().strip("|")
            if previous != line - 1 or "|" not in spans[i][1]["quote"]:
                header = None
            if "|" in spans[i][1]["quote"] and all(
                re.fullmatch(r"\s*:?-{3,}:?\s*", cell) for cell in text.split("|")
            ):
                header = source.get(line - 1)
                if header is not None and "|" in spans[header][1]["quote"]:
                    dividers.add(i)
                else:
                    header = None
            elif header is not None:
                headers[i] = header
            previous = line
    return headers, dividers


def select(question, rows, budget, exclude=()):
    spans = service.evidence_lines(rows, budget=10**8, exclude=exclude)
    if not spans:
        return []
    # SQLite FTS5 supplies English stemming and BM25 within this request only.
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(
            "CREATE VIRTUAL TABLE spans USING fts5(heading, text, tokenize='porter unicode61')"
        )
        db.executemany(
            "INSERT INTO spans(rowid, heading, text) VALUES(?,?,?)",
            [(i, s["heading"], s["text"]) for i, (s, _) in enumerate(spans)],
        )
        lists = []
        for part in service.question_parts(question):
            words = list(dict.fromkeys(re.findall(r"[^\W_]+", part.casefold())))
            expression = " OR ".join(f'"{word}"' for word in words)
            if expression:
                lists.append(
                    [
                        i
                        for (i,) in db.execute(
                            "SELECT rowid FROM spans WHERE spans MATCH ? ORDER BY bm25(spans,0.3,1),rowid",
                            (expression,),
                        )
                    ]
                )

    hits = dict.fromkeys(i for group in zip_longest(*lists) for i in group if i is not None)
    # Nearby original lines retain conditions, list introductions and wrapped sentences.
    order = []
    for i in hits:
        order.append(i)
        for j in (i - 1, i + 1):
            if 0 <= j < len(spans) and spans[j][1]["chunk"] == spans[i][1]["chunk"]:
                order.append(j)
    order.extend(range(len(spans)))

    tokenizer = service.tokenizer()
    packed, used, included = [], 2, set()
    headers, dividers = table_context(spans)
    for i in dict.fromkeys(order):
        if i in included or i in dividers:
            continue
        header = headers.get(i)
        group = [header, i] if header is not None and header not in included else [i]
        records = []
        cost = 0
        for j in group:
            record, cite = spans[j]
            record = dict(record, id=len(packed) + len(records) + 1)
            records.append((record, cite))
            cost += (
                len(
                    tokenizer.encode(
                        json.dumps(record, ensure_ascii=False), add_special_tokens=False
                    ).ids
                )
                + 2
            )
        if used + cost <= budget:
            packed.extend(records)
            included.update(group)
            used += cost
    return packed

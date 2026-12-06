"""Shared scoring for versioned source anchors in RAG evaluations."""

import hashlib
import json


def read(path):
    return json.loads(path.read_text())


def write(path, value):
    with path.open("x") as target:
        json.dump(value, target, ensure_ascii=False, indent=2)
        target.write("\n")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def matches(c, definition):
    doc, anchor, fragment, _ = definition
    loc = c["locator"]
    pos = f"p{loc['page']}" if loc["kind"] == "pdf" else f"L{loc['line']}"
    return c["document"] == doc and pos == anchor and fragment.casefold() in c["quote"].casefold()


def covered(citations, case, labels):
    return [n for n in case["facts"] if any(matches(c, labels[n]) for c in citations)]

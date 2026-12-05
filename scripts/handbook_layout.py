"""Token-budgeted candidate for the pinned handbook. Keep every source span verbatim."""

import hashlib
import json
import re
from pathlib import Path

from scripts.handbook_data import MODEL_REV, REV, sections


def store_names(layout):
    if layout == "markdown":
        return "policy_pilot", "handbook_sections_en"
    if layout == "bounded":
        return "policy_pilot_bounded", "handbook_sections_bounded_en"
    raise ValueError(f"Unknown handbook layout {layout!r}")


def retrieval_text(name, section):
    title = name.removesuffix("/_index").replace("/", " / ").replace("-", " ")
    return "\n".join(
        x for x in (title, section["heading"][:155], section.get("prefix"), section["text"]) if x
    )


def structural_prefixes(lines):
    """Carry a table header or an enclosing list introduction across a chunk boundary."""
    prefixes = {}
    table, parents, previous = "", [], ""
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("|"):
            if not table and i + 1 < len(lines) and re.match(r"^\s*\|?\s*:?-{2,}", lines[i + 1]):
                table = stripped
            elif table:
                prefixes[i] = table
            parents.clear()
        else:
            table = ""
            item = re.match(r"^(\s*)(?:[-*+]\s+|\d+[.)]\s+)", line)
            if item:
                indent = len(item[1].expandtabs())
                while parents and parents[-1][0] >= indent:
                    parents.pop()
                if not parents and previous.endswith(":"):
                    parents.append((-1, previous))
                if parents:
                    prefixes[i] = parents[-1][1]
                if stripped.endswith(":"):
                    parents.append((indent, stripped))
            elif stripped:
                parents.clear()
        if stripped:
            previous = stripped
    return prefixes


def split_line(section, name, count_tokens, budget):
    line = section["text"]
    start = 0
    while start < len(line):
        lo, hi = start, len(line)
        while lo < hi:
            middle = (lo + hi + 1) // 2
            text = retrieval_text(name, dict(section, text=line[start:middle]))
            if count_tokens(text) <= budget:
                lo = middle
            else:
                hi = middle - 1
        if lo == start:
            raise ValueError(
                f"Structural prefix consumes the token budget at {name}:{section['first']}"
            )
        end = lo
        if end < len(line):
            space = line.rfind(" ", start + 1, end)
            if space != -1:
                end = space + 1
        piece = dict(section, first_col=start, last_col=end, text=line[start:end])
        if count_tokens(retrieval_text(name, piece)) > budget:
            piece = dict(section, first_col=start, last_col=lo, text=line[start:lo])
        yield piece
        start = piece["last_col"]


def bounded_sections(path: Path, name, count_tokens, budget=512, *, sections_fn=sections):
    lines = path.read_text().splitlines()
    prefixes = structural_prefixes(lines)
    for original in sections_fn(path):
        cursor = original["first"] - 1
        limit = original["last"]
        while cursor < limit:

            def candidate(stop, cursor=cursor, original=original):
                return {
                    "heading": original["heading"],
                    "first": cursor + 1,
                    "last": stop,
                    "prefix": prefixes.get(cursor, ""),
                    "text": "\n".join(lines[cursor:stop]),
                }

            full = candidate(limit)
            if count_tokens(retrieval_text(name, full)) <= budget:
                yield full
                break
            stop = cursor + 1
            if count_tokens(retrieval_text(name, candidate(stop))) > budget:
                yield from split_line(candidate(stop), name, count_tokens, budget)
                cursor = stop
                continue
            while (
                stop < limit and count_tokens(retrieval_text(name, candidate(stop + 1))) <= budget
            ):
                stop += 1
            yield candidate(stop)
            cursor = stop
            while cursor < limit and not lines[cursor].strip():
                cursor += 1


def prepare(root):
    from tokenizers import Tokenizer

    tokenizer = Tokenizer.from_file(str(root / "model/tokenizer.json"))
    tokenizer.no_truncation()
    tokenizer.no_padding()
    manifest = json.loads((root / "sources.json").read_text())
    if manifest["commit"] != REV:
        raise ValueError("Unexpected source revision")
    pages = {}
    for entry in manifest["pages"]:
        name = entry["file"]
        source = root / "source" / (name + ".md")
        if entry["sha256"] != hashlib.sha256(source.read_bytes()).hexdigest():
            raise ValueError(f"Changed source {name}")
        if source.stat().st_size < 300:
            continue
        pieces = bounded_sections(source, name, lambda text: len(tokenizer.encode(text).ids))
        pages[name] = {
            "sha256": entry["sha256"],
            "sections": [{k: v for k, v in piece.items() if k != "text"} for piece in pieces],
        }
    dest = root / "bounded-layout.json"
    tmp = dest.with_suffix(".tmp")
    tmp.write_text(json.dumps({"corpus": REV, "model": MODEL_REV, "pages": pages}))
    tmp.replace(dest)


def read_prepared(path, entry):
    if hashlib.sha256(path.read_bytes()).hexdigest() != entry["sha256"]:
        raise ValueError("The token layout does not match this source.")
    lines = path.read_text().splitlines()
    for spec in entry["sections"]:
        raw = "\n".join(lines[spec["first"] - 1 : spec["last"]])
        yield dict(spec, text=raw[spec.get("first_col", 0) : spec.get("last_col")])


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    prepare(parser.parse_args().root)


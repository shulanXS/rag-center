"""Materialize public source revisions and their independently verifiable line anchors."""

import argparse
import hashlib
import json
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

from markdown_it import MarkdownIt

from scripts.knowledge_assets import fetch
from scripts.knowledge_pdf import pdf_chunks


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


def bounded_sections(path: Path, name, count_tokens, budget=512, *, sections_fn):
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


def markdown_sections(file, name):
    """Keep short sections and their heading ancestry, including source heading lines."""
    lines = file.read_text().splitlines()
    start = 0
    if lines and lines[0].strip() in {"---", "+++"}:
        delimiter = lines[0].strip()
        end = next((i for i in range(1, len(lines)) if lines[i].strip() == delimiter), None)
        if end is not None and any(re.match(r"^[\w-]+\s*[:=]", line) for line in lines[1:end]):
            start = end + 1
    headings = []
    first = start
    heading = Path(name).stem
    tokens = MarkdownIt("commonmark").parse("\n".join(lines[start:]))
    titles = {
        t.map[0] + start: (int(t.tag[1:]), tokens[n + 1].content)
        for n, t in enumerate(tokens)
        if t.type == "heading_open" and t.map
    }
    for i in range(start, len(lines) + 1):
        title = titles.get(i)
        if title or i == len(lines):
            left, right = first, i
            while left < right and not lines[left].strip():
                left += 1
            while right > left and not lines[right - 1].strip():
                right -= 1
            if left < right:
                yield {
                    "first": left + 1,
                    "last": right,
                    "heading": heading,
                    "text": "\n".join(lines[left:right]),
                }
            if title:
                depth = title[0]
                while headings and headings[-1][0] >= depth:
                    headings.pop()
                headings.append((depth, title[1]))
                heading = " / ".join(text for _, text in headings)
                first = i


def prepare(root, sources, tokenizer_file, additional_sources=()):
    from tokenizers import Tokenizer

    encoder = Tokenizer.from_file(str(tokenizer_file))
    encoder.no_padding()
    encoder.no_truncation()
    documents = []
    for manifest in (sources, *additional_sources):
        for src in json.loads(manifest.read_text()):
            if "paths" not in src:
                documents.append((manifest, src))
                continue
            project, revision = src["project"], src["revision"]
            if not re.fullmatch(r"[0-9a-fA-F]{40}", revision):
                raise ValueError("A full Git commit is required")
            checksums = json.loads(manifest.with_suffix(".sha256.json").read_text())
            for path in src["paths"]:
                uri = f"https://gitlab.com/{project}/-/blob/{revision}/{path}"
                url = (
                    f"https://gitlab.com/api/v4/projects/{quote(project, safe='')}/repository/files/"
                    f"{quote(path, safe='')}/raw?ref={revision}"
                )
                documents.append(
                    (
                        manifest,
                        {
                            "project": project,
                            "path": path,
                            "revision": revision,
                            "library": src["library"],
                            "uri": uri,
                            "url": url,
                            "sha256": checksums[uri],
                        },
                    )
                )

    def load(spec):
        manifest, src = spec
        path, uri, actual = src["path"], src["uri"], src["sha256"]
        if not re.fullmatch(r"[a-f0-9]{64}", actual):
            raise ValueError(f"Invalid SHA-256 for {path}")
        kind = src.get("format", "markdown")
        if kind not in {"markdown", "pdf"}:
            raise ValueError(f"Unsupported format {kind}")
        if "project" not in src and not src.get("document_id"):
            raise ValueError("Provide a stable document_id")
        key = (
            actual
            if kind == "pdf" or "document_id" in src
            else hashlib.sha256(uri.encode()).hexdigest()
        )
        file = root / "originals" / (key + (".pdf" if kind == "pdf" else ".md"))
        if not file.exists() or hashlib.sha256(file.read_bytes()).hexdigest() != actual:
            if "local" in src:
                blob = (manifest.parent / src["local"]).read_bytes()
                if hashlib.sha256(blob).hexdigest() != actual:
                    raise ValueError(f"Checksum mismatch for {path}")
                file.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=file.parent, delete=False) as f:
                    f.write(blob)
                Path(f.name).replace(file)
            else:
                fetch(src["url"], file, expected_sha256=actual)
        base = {
            k: src[k]
            for k in ("project", "library", "path", "document_id", "revision", "uri", "sha256")
            if k in src
        }
        if kind == "pdf":
            chunks = list(pdf_chunks(file, path, actual, lambda t: len(encoder.encode(t).ids)))
            if not chunks:
                raise ValueError(f"No citable text in {path}")
            return {**base, "format": kind, "chunks": chunks}
        chunks = list(
            bounded_sections(
                file,
                path,
                lambda t: len(encoder.encode(t).ids),
                448,
                sections_fn=lambda p: markdown_sections(p, path),
            )
        )
        source_lines = file.read_text().splitlines()
        for c in chunks:
            prefix = c.get("prefix", "")
            if prefix:
                previous = next(
                    (i for i in range(c["first"] - 2, -1, -1) if source_lines[i].strip() == prefix),
                    None,
                )
                if previous is not None:
                    c["context"] = [{"line": previous + 1, "text": source_lines[previous]}]
            c["retrieval_text"] = retrieval_text(path, c)
            if "document_id" in src:
                c["locator"] = {"kind": "markdown", "sha256": actual}
        return {**base, "chunks": chunks}

    root.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(4) as pool:
        data = list(pool.map(load, documents))
    with tempfile.NamedTemporaryFile(mode="w", dir=root, delete=False) as tmp:
        json.dump(data, tmp, ensure_ascii=False)
    Path(tmp.name).replace(root / "catalog.json")
    print(f"{len(data)} documents, {sum(len(d['chunks']) for d in data)} chunks")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("root", type=Path)
    p.add_argument("--sources", type=Path, default=Path("ops/knowledge/sources.json"))
    p.add_argument("--tokenizer", type=Path, required=True)
    p.add_argument("--additional-sources", type=Path, action="append", default=[])
    args = p.parse_args()
    prepare(args.root, args.sources, args.tokenizer, args.additional_sources)

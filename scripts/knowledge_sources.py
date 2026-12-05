"""Materialize public source revisions and their independently verifiable line anchors."""

import argparse
import hashlib
import json
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

from scripts.handbook_data import fetch
from scripts.handbook_layout import bounded_sections, retrieval_text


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
    fence = None
    for i in range(start, len(lines) + 1):
        line = lines[i] if i < len(lines) else ""
        fenced = re.match(r"^ {0,3}(\x60{3,}|~{3,})", line)
        if fenced:
            marker = fenced[1]
            if fence is None:
                fence = marker
            elif (
                marker[0] == fence[0]
                and len(marker) >= len(fence)
                and not line.strip().strip(marker[0])
            ):
                fence = None
        title = re.match(r"^ {0,3}(#{1,6})\s+(.+?)\s*$", line) if not fence else None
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
                depth = len(title[1])
                while headings and headings[-1][0] >= depth:
                    headings.pop()
                headings.append((depth, title[2]))
                heading = " / ".join(text for _, text in headings)
                first = i


def prepare(root, sources, tokenizer_file):
    from tokenizers import Tokenizer

    encoder = Tokenizer.from_file(str(tokenizer_file))
    encoder.no_padding()
    encoder.no_truncation()
    checksums = json.loads(sources.with_suffix(".sha256.json").read_text())
    documents = []
    for src in json.loads(sources.read_text()):
        project, revision, library = (src[k] for k in ("project", "revision", "library"))
        if not re.fullmatch(r"[a-fA-F0-9]{40}", revision):
            raise ValueError("A full Git commit is required")
        for path in src["paths"]:
            documents.append((project, revision, library, path))

    def load(spec):
        project, revision, library, path = spec
        uri = f"https://gitlab.com/{project}/-/blob/{revision}/{path}"
        key = hashlib.sha256(uri.encode()).hexdigest()
        file = root / "originals" / (key + ".md")
        url = (
            f"https://gitlab.com/api/v4/projects/{quote(project, safe='')}/repository/files/"
            f"{quote(path, safe='')}/raw?ref={revision}"
        )
        actual = checksums[uri]
        if not file.exists() or hashlib.sha256(file.read_bytes()).hexdigest() != actual:
            fetch(url, file, expected_sha256=actual)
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
        return {
            "library": library,
            "project": project,
            "path": path,
            "revision": revision,
            "uri": uri,
            "sha256": actual,
            "chunks": chunks,
        }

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
    args = p.parse_args()
    prepare(args.root, args.sources, args.tokenizer)

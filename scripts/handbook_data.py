"""Fetch pinned public inputs and identify evidence by file and source lines."""

import argparse
import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote

import httpx

REV = "9b5844e6d135c9dbea3dbef15b6d73aefbd26018"
PROJECT = "https://gitlab.com/api/v4/projects/gitlab-com%2Fcontent-sites%2Fhandbook"
MODEL = "BAAI/bge-small-en-v1.5"
MODEL_REV = "5c38ec7c405ec4b44b94cc5a9bb96e735b38267a"
PAGES = [
    "finance/expenses",
    "finance/payroll",
    "finance/spending-company-money",
    "finance/authorization-matrix",
    "finance/timekeeping/_index",
    "finance/procurement/_index",
    "finance/accounts-payable/_index",
    "finance/travel/_index",
    "finance/growth-and-development/_index",
    "people-group/general-onboarding/_index",
    "people-group/offboarding/_index",
    "people-group/time-off-and-absence/_index",
    "people-group/acceptable-use-policy",
    "people-group/celebrations",
    "people-group/contracts-probation-periods",
    "people-group/directly-responsible-individuals",
    "people-group/employment-solutions",
    "people-group/engagement",
    "people-group/givelab-volunteer-initiatives",
    "people-group/guidance-on-feedback",
    "people-group/organizational-change-management",
    "people-group/orientation-identity",
    "people-group/promotions-transfers",
    "people-group/pronouns",
    "people-group/relocation",
    "people-group/visas",
    "people-group/team-member-relations",
]


def fetch(url, file, *, expected_sha256=None):
    with httpx.Client(
        transport=httpx.HTTPTransport(retries=2), follow_redirects=True, timeout=120
    ) as client:
        res = client.get(url)
        res.raise_for_status()
    file.parent.mkdir(parents=True, exist_ok=True)
    if expected_sha256 and hashlib.sha256(res.content).hexdigest() != expected_sha256:
        raise ValueError(f"Checksum mismatch for {file.name}")
    with NamedTemporaryFile(dir=file.parent, delete=False) as stream:
        stream.write(res.content)
        tmp = Path(stream.name)
    tmp.replace(file)


def sections(path, limit=145):
    """Keep source lines intact and carry the heading separately from the cited text."""
    lines = path.read_text().splitlines()
    start = 0
    if lines and lines[0].strip() in ("---", "+++"):
        start = next(i for i in range(1, len(lines)) if lines[i].strip() == lines[0].strip()) + 1
    heading, first, words = path.stem, None, 0
    for i in range(start, len(lines) + 1):
        line = lines[i] if i < len(lines) else ""
        title = re.match(r"^#{1,6}\s+(.+?)\s*$", line)
        if first is not None and (
            title
            or i == len(lines)
            or (words >= limit and not line.startswith("|") and not lines[i - 1].startswith("|"))
            or words > limit * 2
        ):
            last = i
            while last > first and not lines[last - 1].strip():
                last -= 1
            body = "\n".join(lines[first:last])
            if len(body.strip()) >= 20:
                yield {"heading": heading, "text": body, "first": first + 1, "last": last}
            first, words = None, 0
        if title:
            heading = title[1]
        elif line.strip():
            if first is None:
                first = i
            words += len(line.split())


def evidence_coverage(groups, ranked, limit):
    """Each required fact is satisfied by any one of its equivalent original source lines."""
    return sum(
        any(
            path == file and first <= line <= last
            for path, first, last in ranked[:limit]
            for file, line in alternatives
        )
        for alternatives in groups
    ) / len(groups)


def prepare(root):
    def page(name):
        filename = "content/handbook/" + name + ".md"
        file = root / "source" / (name + ".md")
        fetch(f"{PROJECT}/repository/files/{quote(filename, safe='')}/raw?ref={REV}", file)
        return {"file": name, "sha256": hashlib.sha256(file.read_bytes()).hexdigest()}

    root.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(5) as pool:
        manifest = list(pool.map(page, PAGES))
    (root / "sources.json").write_text(json.dumps({"commit": REV, "pages": manifest}, indent=2))


def weights(root):
    files = [
        "config.json",
        "modules.json",
        "config_sentence_transformers.json",
        "sentence_bert_config.json",
        "1_Pooling/config.json",
        "tokenizer.json",
        "tokenizer_config.json",
        "special_tokens_map.json",
        "vocab.txt",
        "model.safetensors",
    ]
    with ThreadPoolExecutor(3) as pool:
        list(
            pool.map(
                lambda f: fetch(
                    f"https://huggingface.co/{MODEL}/resolve/{MODEL_REV}/{f}", root / "model" / f
                ),
                files,
            )
        )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=["source", "weights", "scifact"])
    p.add_argument("root", type=Path)
    a = p.parse_args()
    if a.action == "source":
        prepare(a.root)
    elif a.action == "weights":
        weights(a.root)
    else:
        fetch(
            "https://public.ukp.informatik.tu-darmstadt.de/thakur/BEIR/datasets/scifact.zip",
            a.root / "scifact.zip",
            expected_sha256="536e14446a0ba56ed1398ab1055f39fe852686ecad24a6306c80c490fa8e0165",
        )

"""Independent SciFact document-level benchmark plus a development-only chunking check."""

import argparse
import csv
import hashlib
import io
import json
import math
import os
import zipfile
from pathlib import Path

import httpx
import numpy as np
import torch
from sentence_transformers import SentenceTransformer

from scripts.handbook_data import MODEL_REV, REV, evidence_coverage, sections
from scripts.handbook_layout import bounded_sections, retrieval_text

PREFIX = "Represent this sentence for searching relevant passages: "


def embed(model, texts, batch=48):
    return model.encode(texts, batch_size=batch, normalize_embeddings=True, show_progress_bar=False)


def main(root, out):
    from ir_measures import Qrel, Recall, ScoredDoc, calc_aggregate, nDCG

    torch.set_num_threads(3)
    model = SentenceTransformer(str(root / "model"), device="cpu", local_files_only=True)
    with zipfile.ZipFile(root / "scifact.zip") as z:

        def records(name):
            return [json.loads(line) for line in z.read("scifact/" + name).splitlines()]

        docs = records("corpus.jsonl")
        qs = {r["_id"]: r["text"] for r in records("queries.jsonl")}
        labels = [
            Qrel(r["query-id"], r["corpus-id"], int(r["score"]))
            for r in csv.DictReader(
                io.StringIO(z.read("scifact/qrels/test.tsv").decode()), delimiter="\t"
            )
        ]
    qids = sorted({r.query_id for r in labels})
    ids = np.array([d["_id"] for d in docs])
    texts = [d["title"] + "\n" + d["text"] for d in docs]
    vectors = embed(model, texts)
    sim = embed(model, [PREFIX + qs[q] for q in qids]) @ vectors.T
    es = "http://127.0.0.1:18869"
    index = (
        "handbook_public_scifact_"
        + hashlib.sha256((root / "scifact.zip").read_bytes()).hexdigest()[:12]
    )
    runs = {m: [] for m in ("bm25", "vector", "hybrid")}
    with httpx.Client(base_url=es, timeout=60, trust_env=False) as client:
        if client.head("/" + index).status_code == 404:
            client.put(
                "/" + index,
                json={
                    "mappings": {"properties": {"body": {"type": "text", "analyzer": "english"}}}
                },
            ).raise_for_status()
        for i in range(0, len(ids), 200):
            lines = []
            for j in range(i, min(i + 200, len(ids))):
                lines.extend(
                    [json.dumps({"index": {"_id": str(ids[j])}}), json.dumps({"body": texts[j]})]
                )
            r = client.post(
                f"/{index}/_bulk",
                content="\n".join(lines) + "\n",
                headers={"Content-Type": "application/x-ndjson"},
            )
            r.raise_for_status()
            if r.json()["errors"]:
                raise ValueError("SciFact indexing failed")
        client.post(f"/{index}/_refresh").raise_for_status()
        for i, q in enumerate(qids):
            hits = client.post(
                f"/{index}/_search",
                json={"size": 100, "_source": False, "query": {"match": {"body": qs[q]}}},
            )
            hits.raise_for_status()
            lexical = [h["_id"] for h in hits.json()["hits"]["hits"]]
            dense = ids[np.argsort(-sim[i], kind="stable")[:100]].tolist()
            fused = {}
            for ranking in (lexical, dense):
                for n, doc in enumerate(ranking, 1):
                    fused[doc] = fused.get(doc, 0) + 1 / (60 + n)
            for key, ranking in (
                ("bm25", lexical),
                ("vector", dense),
                ("hybrid", sorted(fused, key=lambda d: (-fused[d], d))[:100]),
            ):
                runs[key].extend(ScoredDoc(q, d, 1 / (j + 1)) for j, d in enumerate(ranking))
    scores = {
        m: {
            str(k): float(v)
            for k, v in calc_aggregate([nDCG @ 10, Recall @ 20], labels, run).items()
        }
        for m, run in runs.items()
    }
    result = {
        "corpus": "BEIR/SciFact",
        "zip_sha256": hashlib.sha256((root / "scifact.zip").read_bytes()).hexdigest(),
        "encoder": MODEL_REV,
        "docs": len(docs),
        "test_queries": len(qids),
        "metrics": scores,
        "top20": {
            m: {q: [d.doc_id for d in run if d.query_id == q][:20] for q in qids}
            for m, run in runs.items()
        },
    }
    out.write_text(json.dumps(result))
    print(scores, flush=True)


def chunking(root, out):
    torch.set_num_threads(3)
    model = SentenceTransformer(str(root / "model"), device="cpu", local_files_only=True)
    qs = [
        c
        for l in Path("eval/fixtures/handbook_en.jsonl").read_text().splitlines()
        if (c := json.loads(l))["split"] == "dev" and c["gold"]
    ]
    queries = embed(model, [PREFIX + c["question"] for c in qs])
    output = {}
    for size in (75, 145):
        docs = []
        for item in json.loads((root / "sources.json").read_text())["pages"]:
            path = root / "source" / (item["file"] + ".md")
            if path.stat().st_size >= 300:
                docs.extend((item["file"], s) for s in sections(path, size))
        sim = queries @ embed(model, [s["text"] for _, s in docs]).T
        cases = []
        for c, scores in zip(qs, sim):
            gold = {
                i
                for i, (f, s) in enumerate(docs)
                for name, line in c["gold"]
                if f == name and s["first"] <= line <= s["last"]
            }
            order = np.argsort(-scores, kind="stable")[:20]
            val = sum(1 / math.log2(j + 2) for j, d in enumerate(order[:10]) if d in gold)
            cases.append(
                {
                    "id": c["id"],
                    "ndcg10": val / sum(1 / math.log2(j + 2) for j in range(min(10, len(gold)))),
                    "recall20": len(gold & set(order)) / len(gold),
                }
            )
        output[str(size)] = {
            "chunks": len(docs),
            "ndcg10": float(np.mean([c["ndcg10"] for c in cases])),
            "cases": cases,
        }
    out.write_text(json.dumps({"source": REV, "encoder": MODEL_REV, "dev_only": output}, indent=2))


def token_layout(root, out):
    """Compare the deployed heading-aware representation to the bounded candidate on development."""
    from tokenizers import Tokenizer

    torch.set_num_threads(1)
    tokenizer = Tokenizer.from_file(str(root / "model/tokenizer.json"))
    tokenizer.no_truncation()
    tokenizer.no_padding()

    def count(text):
        return len(tokenizer.encode(text).ids)

    model = SentenceTransformer(str(root / "model"), device="cpu", local_files_only=True)
    model.max_seq_length = 512
    cases = [
        row
        for line in Path("eval/fixtures/handbook_en.jsonl").read_text().splitlines()
        if (row := json.loads(line))["split"] == "dev" and row["gold"]
    ]
    queries = embed(model, [PREFIX + case["question"] for case in cases])
    pages = json.loads((root / "sources.json").read_text())["pages"]
    result = {}
    for label in ("published_heading", "bounded_512"):
        docs = []
        for entry in pages:
            name = entry["file"]
            path = root / "source" / (name + ".md")
            if path.stat().st_size < 300:
                continue
            lines = path.read_text().splitlines()
            chunks = (
                sections(path)
                if label == "published_heading"
                else bounded_sections(path, name, count)
            )
            for s in chunks:
                raw = "\n".join(lines[s["first"] - 1 : s["last"]])
                assert s["text"] == raw[s.get("first_col", 0) : s.get("last_col")]
                docs.append((name, s))
        inputs = [retrieval_text(name, s) for name, s in docs]
        sizes = [count(t) for t in inputs]
        sim = queries @ embed(model, inputs).T
        records = []
        for case, scores in zip(cases, sim, strict=True):
            ranking = [
                [docs[j][0], docs[j][1]["first"], docs[j][1]["last"]]
                for j in np.argsort(-scores, kind="stable")[:20]
            ]
            groups = case.get("evidence_groups", [[anchor] for anchor in case["gold"]])
            cov = evidence_coverage(groups, ranking, 5)
            records.append(
                {
                    "id": case["id"],
                    "all_required_at_5": cov == 1,
                    "source_line_recall_at_20": evidence_coverage(groups, ranking, 20),
                    "ranked": ranking,
                }
            )
        result[label] = {
            "chunks": len(docs),
            "over_512": sum(size > 512 for size in sizes),
            "maximum_tokens": max(sizes),
            "windows_with_structural_prefix": sum(bool(s.get("prefix")) for _, s in docs),
            "all_required_at_5": sum(r["all_required_at_5"] for r in records),
            "queries": len(records),
            "source_line_recall_at_20": float(
                np.mean([r["source_line_recall_at_20"] for r in records])
            ),
            "cases": records,
        }
    out.write_text(json.dumps({"dev_only": result, "source": REV, "encoder": MODEL_REV}, indent=2))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=["scifact", "chunking", "token-layout"])
    p.add_argument("output", type=Path)
    a = p.parse_args()
    runners = {"scifact": main, "chunking": chunking, "token-layout": token_layout}
    runners[a.action](Path(os.environ["HANDBOOK_DATA"]), a.output)

"""Prepare pinned public evidence labels and CPU embeddings for the retrieval experiment."""

import argparse
import hashlib
import json
import os
import resource
import shutil
import tempfile
import urllib.request
from pathlib import Path
from time import perf_counter

DATA_REV = "538b29936f988ee063fb789ad5d3aef3bf217932"
MODEL_REV = "7999e1d3359715c523056ef9478215996d62a620"
DATA_FILES = {
    "corpus.jsonl": "15c77a1333d947ec88cf4cb4c99d70dafd946ec91d35f2bbc77824817c7f7fa4",
    "example/test.json": "22dbcb4d40185403205cad22ec2dd9bae5adb3deda7966232a140c23a10656ba",
}
MODEL_FILES = (
    "config.json",
    "tokenizer.json",
    "tokenizer_config.json",
    "special_tokens_map.json",
    "vocab.txt",
    "modules.json",
    "config_sentence_transformers.json",
    "sentence_bert_config.json",
    "1_Pooling/config.json",
    "model.safetensors",
)


def fetch(url, path, checksum=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and (
        not checksum or hashlib.sha256(path.read_bytes()).hexdigest() == checksum
    ):
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
    try:
        with urllib.request.urlopen(url, timeout=60) as response, temporary.open("wb") as target:
            shutil.copyfileobj(response, target)
        if checksum and hashlib.sha256(temporary.read_bytes()).hexdigest() != checksum:
            raise ValueError(f"Checksum mismatch for {path}")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def order(value):
    return hashlib.sha256(f"rag-policy-eval-v1:{value}".encode()).digest()


def public_data(work):
    for name, digest in DATA_FILES.items():
        fetch(
            f"https://raw.githubusercontent.com/oneal2000/LeCoQA/{DATA_REV}/data/{name}",
            work / "data" / Path(name).name,
            digest,
        )
    raw = json.loads((work / "data/test.json").read_text())
    queries = sorted(raw, key=lambda row: order(row["query_id"]))[:100]
    corpus = [
        json.loads(line)
        for line in (work / "data/corpus.jsonl").read_text().splitlines()
        if line.strip()
    ]
    by_id = {str(d["id"]): d for d in corpus}
    gold = {str(i) for q in queries for i in q["match_id"]}
    if not gold <= by_id.keys() or any(not q["match_id"] for q in queries):
        raise ValueError("Public evidence labels do not resolve")
    for q in queries:
        if {by_id[str(i)]["name"].strip() for i in q["match_id"]} != {
            name.strip() for name in q["match_name"]
        }:
            raise ValueError(f"Evidence label disagrees with corpus for {q['query_id']}")
    distractors = sorted(by_id.keys() - gold, key=order)[: 10000 - len(gold)]
    docs = [by_id[i] for i in sorted(gold | set(distractors))]
    questions = [
        {
            "id": str(q["query_id"]),
            "query": q["问题"],
            "gold": list(map(str, q["match_id"])),
            "primary_statute": q["match_name"][0].rsplit("第", 1)[0],
        }
        for q in queries
    ]
    return docs, questions


def main(work, policy_fixture=None, model_dir=None):
    import numpy as np
    import torch
    from sentence_transformers import SentenceTransformer

    work.mkdir(exist_ok=True, parents=True)
    model_dir = model_dir or work / "model"
    for name in MODEL_FILES:
        fetch(
            f"https://huggingface.co/BAAI/bge-small-zh-v1.5/resolve/{MODEL_REV}/{name}",
            model_dir / name,
            "354763b9b1357bc9c44f62c6be2276321081ed2567773608c0d0785b61d5a026"
            if name == "model.safetensors"
            else None,
        )
    dataset = {}
    if policy_fixture:
        data = json.loads(policy_fixture.read_text())
        docs, questions = data["docs"], data["questions"]
        dataset = data.get("dataset", {})
    else:
        docs, questions = public_data(work)
    (work / "corpus.json").write_text(json.dumps(docs, ensure_ascii=False))
    (work / "questions.json").write_text(json.dumps(questions, ensure_ascii=False))
    torch.set_num_threads(min(4, os.cpu_count() or 1))
    encoder = SentenceTransformer(str(model_dir), device="cpu", local_files_only=True)
    texts = [d["name"] + " " + d["content"] for d in docs]
    start = perf_counter()
    embeddings = encoder.encode(
        texts, batch_size=16, normalize_embeddings=True, show_progress_bar=False
    )
    np.save(work / "corpus.npy", embeddings)
    timings, vectors = [], []
    for q in questions:
        t = perf_counter()
        vectors.append(
            encoder.encode(
                "为这个句子生成表示以用于检索相关文章：" + q["query"], normalize_embeddings=True
            )
        )
        timings.append((perf_counter() - t) * 1000)
    np.save(work / "queries.npy", vectors)
    (work / "encoder.json").write_text(
        json.dumps(
            {
                "model_revision": MODEL_REV,
                "data_revision": None if policy_fixture else DATA_REV,
                "data_sha256": hashlib.sha256(policy_fixture.read_bytes()).hexdigest()
                if policy_fixture
                else DATA_FILES,
                "threads": torch.get_num_threads(),
                "encoder_peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                "dataset": dataset,
                "dim": embeddings.shape[1],
                "elapsed_s": perf_counter() - start,
                "query_ms": timings,
                "encoder": "BAAI/bge-small-zh-v1.5",
                "torch": torch.__version__,
            },
            indent=2,
        )
    )
    print(f"{len(questions)} queries, {len(docs)} passages, {embeddings.shape[1]} dimensions")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("--fixture", "--policy-fixture", dest="policy_fixture", type=Path)
    parser.add_argument("--model-dir", type=Path)
    args = parser.parse_args()
    main(args.work, args.policy_fixture, args.model_dir)

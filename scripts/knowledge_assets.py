"""Fetch pinned model files used for the local reader and optional reranking experiment."""

import argparse
import hashlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import NamedTemporaryFile

import httpx

from app.knowledge import MODEL, MODEL_REV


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


RERANK_MODEL = "cross-encoder/ms-marco-MiniLM-L6-v2"
RERANK_SHA = "233902d25c440f23af6f7d6e94d2946bac0bee0a"
READER_SHA = "a09a35458c702b33eeacc393d103063234e8bc28"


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


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("asset", choices=["reranker", "reader", "encoder"])
    p.add_argument("root", type=Path)
    a = p.parse_args()
    if a.asset == "encoder":
        weights(a.root)
        return
    if a.asset == "reader":
        fetch(
            f"https://huggingface.co/Qwen/Qwen2.5-7B-Instruct/resolve/{READER_SHA}/tokenizer.json",
            a.root / "reader-tokenizer.json",
        )
        return

    def download(name):
        fetch(
            f"https://huggingface.co/{RERANK_MODEL}/resolve/{RERANK_SHA}/{name}",
            a.root / "reranker" / name,
        )

    with ThreadPoolExecutor(3) as pool:
        list(
            pool.map(
                download,
                [
                    "config.json",
                    "tokenizer.json",
                    "tokenizer_config.json",
                    "special_tokens_map.json",
                    "vocab.txt",
                    "model.safetensors",
                ],
            )
        )


if __name__ == "__main__":
    main()

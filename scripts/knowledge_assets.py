"""Fetch pinned model files used for the local reader and optional reranking experiment."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from scripts.handbook_data import fetch

RERANK_MODEL = "cross-encoder/ms-marco-MiniLM-L6-v2"
RERANK_SHA = "233902d25c440f23af6f7d6e94d2946bac0bee0a"
READER_SHA = "a09a35458c702b33eeacc393d103063234e8bc28"


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("asset", choices=["reranker", "reader"])
    p.add_argument("root", type=Path)
    a = p.parse_args()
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

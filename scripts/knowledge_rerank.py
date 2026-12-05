"""Score development candidates in the isolated CPU model environment."""

import json
import os
import sys
from pathlib import Path

import torch
from sentence_transformers import CrossEncoder


def main():
    torch.set_num_threads(4)
    model = CrossEncoder(
        str(Path(os.environ["KNOWLEDGE_DATA"]) / "reranker"), device="cpu", local_files_only=True
    )
    for line in sys.stdin:
        question, passages = json.loads(line)
        scores = (
            model.predict([(question, p) for p in passages], batch_size=8, show_progress_bar=False)
            if passages
            else []
        )
        print(json.dumps(sorted(range(len(scores)), key=lambda i: -float(scores[i]))), flush=True)


if __name__ == "__main__":
    main()

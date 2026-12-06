"""Local three-class natural language inference worker in the existing CPU encoder environment."""

import json
import sys

import torch
from transformers import AutoModelForSequenceClassification, AutoTokenizer


def main():
    torch.set_num_threads(2)
    tokenizer = AutoTokenizer.from_pretrained(sys.argv[1], local_files_only=True)
    model = AutoModelForSequenceClassification.from_pretrained(
        sys.argv[1], local_files_only=True, use_safetensors=True
    ).eval()
    classes = {
        "entailment": "supported",
        "contradiction": "contradicted",
        "neutral": "insufficient",
    }
    labels = [classes[model.config.id2label[i].lower()] for i in range(model.config.num_labels)]
    results = []
    with torch.inference_mode():
        for row in json.load(sys.stdin):
            quotes = row["quotes"]
            if not quotes:
                results.append({"label": "insufficient", "examined_evidence_ids": []})
                continue
            pair = tokenizer(" ".join(quotes), row["claim"], truncation=False, return_tensors="pt")
            if pair["input_ids"].shape[1] > model.config.max_position_embeddings:
                results.append(
                    {
                        "error": "Evidence and statement exceed the NLI context; no text was truncated."
                    }
                )
                continue
            logits = model(**pair).logits[0]
            results.append(
                {
                    "label": labels[int(logits.argmax())],
                    "examined_evidence_ids": list(range(1, len(quotes) + 1)),
                }
            )
    json.dump(results, sys.stdout)


if __name__ == "__main__":
    main()

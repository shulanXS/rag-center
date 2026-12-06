"""CPU-only, loopback sentence encoder for the employee knowledge service."""

import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import torch
from sentence_transformers import SentenceTransformer


def main():
    torch.set_num_threads(4)
    root = Path(os.getenv("KNOWLEDGE_MODEL_DIR", "/tmp/rag-knowledge/model"))
    model = SentenceTransformer(str(root), device="cpu", local_files_only=True)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != "/embeddings":
                return self.send_error(404)
            n = int(self.headers.get("content-length", 0))
            if not 0 < n <= 2_000_000:
                return self.send_error(413)
            texts = json.loads(self.rfile.read(n))["input"]
            vectors = model.encode(texts, batch_size=24, normalize_embeddings=True).tolist()
            body = json.dumps(
                {"data": [{"embedding": v, "index": i} for i, v in enumerate(vectors)]}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    port = int(os.getenv("KNOWLEDGE_ENCODER_PORT", "18870"))
    HTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    main()

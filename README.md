# Employee Knowledge RAG

An employee asks a question across the libraries they can read, receives a source-grounded answer or a partial answer, and can reopen the cited lines at a pinned revision. The public acceptance corpus covers GitLab Support and Reliability. Employee identities and access grants are local fixtures.

## Start locally

Follow the [installation and launch commands](docs/knowledge-rag.md#run-from-a-checkout) to prepare the corpus, encoder and OIDC realm. Open the employee portal at <http://127.0.0.1:18965>.

## How it works

- **Ingestion** — pinned Markdown → line-anchored chunks → cached embeddings → PostgreSQL outbox → verified Elasticsearch generation → atomic publication.
- **Question** — OIDC session → permission-scoped dense retrieval → evidence budget → local Ollama reader → verbatim citations and a private answer receipt. Search also supports BM25 and reciprocal rank fusion.
- **Reopen** — check current library access, withdrawal and active revision before returning a receipt or source.

## Evidence

Across 48 held-out questions the single-pass default met the blinded rubric on 24. An optional second pass met it on 30, but at 0.5 QA requests/sec it dropped six arrivals and exceeded the compound-question latency budget. The local measurements cover 18 English documents and one automated reviewer. [Protocol, measured results and interview notes](docs/knowledge-rag.md) · [Raw release evidence](eval/results/knowledge/release) · [Post-refactor verification](eval/results/knowledge/cutover.json)

The frozen policy, hotel and handbook implementations, their original commands and the code used to record the benchmark are available at Git revision `e8e4e532257828035c433fde971c659f86777b21`. To replay one without changing this checkout, run `git clone . ../rag-pilots` and then `git -C ../rag-pilots switch --detach e8e4e532257828035c433fde971c659f86777b21`.

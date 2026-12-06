# Employee Knowledge RAG

Employees ask questions across Support, Reliability and Finance, receive conclusions and evidence for each requested item, and can open the cited Markdown line or highlighted PDF region. The corpus combines public GitLab documentation with pinned federal travel sources. Employee identities and grants are local fixtures.

## Reproduce from a clean checkout

Run these commands from the repository root in Bash on Linux or WSL2. The first check uses the committed questions, answers and load traces. The live demo additionally needs Docker with Compose, a running Ollama server, and network access for the pinned encoder, tokenizer and public documents. The measured machine used an 8 GB NVIDIA GPU for Ollama and four CPU threads for the encoder.

The [clean-checkout run](eval/results/knowledge/clean-checkout/run.json) records the tested commit, fresh index fingerprint, real login and citation checks, full test count, k6 window and independent replay of the 18-statement grounding evaluation.

### 1. Check the release evidence

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and use its locked Python 3.11 environment. Two database integration tests skip until a test database is supplied in step 2.

```bash
uv sync --locked --python 3.11 --extra dev
.venv/bin/python -m pytest -q
.venv/bin/python -m scripts.knowledge_reader_budget verify
```

The verifier should report `"passed": true` for the archived three-window workload and the two quality panels. New measurements require the live services. The [reader study](docs/knowledge-reader-recovery.md) gives the full paired evaluation and k6 commands.

### 2. Build the live demo

Start [Ollama](https://ollama.com/download) on its usual port 11434. Use an empty data directory and fresh Docker volumes for a first run. The default local ports are 18965 for the API, 18966 for Keycloak, 18967 for PostgreSQL, 18969 for Elasticsearch and 18870 for the encoder. On a shared machine set `COMPOSE_PROJECT_NAME`, `KNOWLEDGE_PUBLIC_URL`, `KNOWLEDGE_IDP_PORT`, `KNOWLEDGE_PG_PORT`, `KNOWLEDGE_ES_PORT` and `KNOWLEDGE_ENCODER_PORT` to a separate project and free loopback ports in all terminals before setup.

```bash
export KNOWLEDGE_DATA="${KNOWLEDGE_DATA:-$PWD/.rag-local}"
export KNOWLEDGE_MODEL_DIR="$KNOWLEDGE_DATA/model"
export ENCODER_ENV="$KNOWLEDGE_DATA/encoder-env"
mkdir -p "$KNOWLEDGE_DATA"
uv venv "$ENCODER_ENV" --python 3.11
uv pip install --python "$ENCODER_ENV/bin/python" --no-deps --index-url https://download.pytorch.org/whl/cpu 'torch==2.8.0+cpu'
uv pip install --python "$ENCODER_ENV/bin/python" --requirement ops/knowledge/encoder-requirements.txt
.venv/bin/python -m scripts.knowledge_assets encoder "$KNOWLEDGE_DATA"
.venv/bin/python -m scripts.knowledge_assets reader "$KNOWLEDGE_DATA"
ollama pull qwen2.5:latest
.venv/bin/python -m scripts.knowledge_sources "$KNOWLEDGE_DATA" --tokenizer "$KNOWLEDGE_MODEL_DIR/tokenizer.json" \
  --additional-sources ops/knowledge/finance/sources.json \
  --additional-sources eval/fixtures/evidence_release/sources.json
.venv/bin/python -m scripts.knowledge_pilot infra
.venv/bin/python -m scripts.knowledge_pilot init
```

The expected catalog has **35 documents and 397 chunks**. The archived answers used Ollama model ID `845dbda0ea48`; compare `ollama list` with the [recorded model and tokenizer hashes](eval/results/knowledge/reader-output-budget/environment.json) when comparing answer quality.

In a second terminal in this checkout, start the CPU encoder. Use the same data directory and port overrides in every terminal.

```bash
export KNOWLEDGE_DATA="${KNOWLEDGE_DATA:-$PWD/.rag-local}"
export KNOWLEDGE_MODEL_DIR="$KNOWLEDGE_DATA/model"
"$KNOWLEDGE_DATA/encoder-env/bin/python" -m scripts.knowledge_encoder
```

Back in the setup terminal, configure access for the synthetic employee and reviewer before publishing. The import computes embeddings, verifies the new Elasticsearch index and activates the generation. Run the full suite against the local fixture database, then start the employee API.

```bash
P=.venv/bin/python
EMP=34000000-0000-4000-8000-000000000001
HR=34000000-0000-4000-8000-000000000002
$P -m scripts.knowledge_pilot exec -m app.knowledge.index restrict finance gsa/card "$HR"
$P -m scripts.knowledge_pilot exec -m app.knowledge.index grant "$EMP" finance
$P -m scripts.knowledge_pilot exec -m app.knowledge.index grant "$HR" finance
$P -m scripts.knowledge_pilot import
TEST_DATABASE_URL="postgresql+psycopg://postgres:synthetic-local-only@127.0.0.1:${KNOWLEDGE_PG_PORT:-18967}/knowledge" $P -m pytest -q
$P -m scripts.knowledge_pilot serve
```

Open [the employee portal](http://127.0.0.1:18965) or the configured `KNOWLEDGE_PUBLIC_URL`. Sign in as `hr` with fixture password `demo-hr-only` and ask “In HTTPX, what is the default maximum number of connections?” The source gives 100. From another terminal, the following smoke check signs in both fixture identities, submits that question, verifies the answer, reopens the owner's receipt, matches citations to their originals and checks that the second employee cannot read the private receipt.

```bash
export KNOWLEDGE_DATA="${KNOWLEDGE_DATA:-$PWD/.rag-local}"
.venv/bin/python -m scripts.knowledge_pilot smoke
```

### Optional five-minute load replay

Install the [k6 CLI](https://grafana.com/docs/k6/latest/set-up/install-k6/) on your path, or set `K6` to its executable. The archived windows used k6 v2.4.0. From the smoke-test terminal, use an empty output directory for each run. The runner sends six questions per minute and reopens each successful receipt. Compare completed, failed, dropped and P95 against the stored windows; model timing and answers can vary by machine.

```bash
OUT=$(mktemp -d "$KNOWLEDGE_DATA/load-XXXXXX")
.venv/bin/python -m scripts.knowledge_pilot exec -m scripts.knowledge_load \
  --phase answers --server-defaults --rounds 1 --seconds 300 --per-minute 6 \
  --workload eval/fixtures/knowledge_cross_load.json --out "$OUT"
```

To stop the demo, interrupt the API and encoder in their terminals. From the setup terminal, stop the project's containers with `KNOWLEDGE_REALM="$KNOWLEDGE_DATA/realm.json" docker compose -f ops/knowledge/compose.yml stop`. The indexed fixture remains in its volumes.

## How it works

- **Ingestion** — pinned Markdown and born-digital PDF → chunks linked to original lines or page regions → cached embeddings → PostgreSQL outbox → verified Elasticsearch generation → atomic publication.
- **Question** — OIDC session → permission-scoped dense retrieval → evidence budget → local Ollama reader → verbatim citations and a private answer receipt. Search also supports BM25 and reciprocal rank fusion.
- **Reopen** — check current library and document access, withdrawal and active revision for every model input before returning a receipt or source.

## Evidence

The [grounding and latency study](docs/knowledge-grounding-profile.md) evaluates individual statements against their own citations and profiles the default employee request from query encoding to receipt write. It includes a local CPU evaluator, a paired prompt experiment and per-stage k6 timings.

The default reader can recover a truncated structured response with one bounded, citation-only model call over the same authorized evidence. The [reader recovery study](docs/knowledge-reader-recovery.md) covers paired answer quality and authenticated open-loop load.

The [release study](docs/knowledge-evidence-release.md) compares five policies on 48 held-out questions and records the decision to keep dense, single-pass retrieval. It includes a per-question replay command, four résumé bullets and interview questions. The [27 k6 windows](eval/results/knowledge/evidence-release/load-report.md) report answer-and-receipt latency, failures and dropped arrivals on one workstation.

Inspect the ranked passages, the exact evidence sent to the reader, and the final citations for any of 32 confirmation questions in the [frozen single-pass evidence trace](docs/knowledge-reader-audit.md#frozen-single-pass-evidence-trace).

The single-pass reader in that confirmation study improved from 15/32 to 18/32 complete answers on a separate 32-question confirmation set. One redundant missing item and two incorrectly scoped refusals were fixed, with zero previously passing questions lost and one inference per question. Cross-document results stayed at 2/8. An earlier candidate fell from 16/32 to 4/32 on a different new set and was rejected. [Twelve-question diagnosis, both experiments and reproduction](docs/knowledge-reader-audit.md)

In the historical mixed-format run, the single-pass reader passed 20/32 new held-out questions and the targeted policy passed 22/32 in a blinded single-assessor review. The candidate dropped a scheduled arrival at 0.25 QA requests/sec, so the employee profile keeps single-pass retrieval. The corpus contains 23 documents and 348 chunks. [New benchmark evidence](eval/results/knowledge/cross) · [Implementation and interview notes](docs/knowledge-cross.md)

In the archived GitLab-only benchmark, across 48 held-out questions the single-pass default met the blinded rubric on 24. An optional second pass met it on 30, but at 0.5 QA requests/sec it dropped six arrivals and exceeded the compound-question latency budget. The local measurements cover 18 English documents and one automated reviewer. [Protocol, measured results and interview notes](docs/knowledge-rag.md) · [Raw release evidence](eval/results/knowledge/release) · [Post-refactor verification](eval/results/knowledge/cutover.json)

The frozen policy, hotel and handbook implementations, their original commands and the code used to record the benchmark are available at Git revision `e8e4e532257828035c433fde971c659f86777b21`. To replay one without changing this checkout, run `git clone . ../rag-pilots` and then `git -C ../rag-pilots switch --detach e8e4e532257828035c433fde971c659f86777b21`.

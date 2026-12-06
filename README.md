# Employee Knowledge RAG

Employees ask questions across Support, Reliability and Finance, receive conclusions and evidence for each requested item, and can open the cited Markdown line or highlighted PDF region. The corpus combines public GitLab documentation with pinned federal travel sources. Employee identities and grants are local fixtures.

## Reproduce from a clean checkout

Use Bash on Linux or WSL2. Live questions send the question and authorized source excerpts to the configured DeepSeek API. PostgreSQL, Elasticsearch, OIDC, document storage and the BGE embedding service run locally.

### 1. Install and configure

```bash
uv sync --locked --python 3.11 --extra dev
.venv/bin/python -m pytest -q
test -e .env || cp .env.example .env
```

Set `LLM_API_KEY` in the ignored `.env` or process environment. The default model is `deepseek-flash` at `https://api.deepseek.com`. Environment variables take precedence. To use a different file set `DEEPSEEK_ENV_FILE`. Tests can run offline with respect to the reader. Live setup needs network access for the API, pinned tokenizer, encoder and public documents.

### 2. Build the live demo

Start Docker with Compose. Use an empty data directory and fresh Docker volumes for a first run. The default local ports are 18965 for the API, 18966 for Keycloak, 18967 for PostgreSQL, 18969 for Elasticsearch and 18870 for the encoder. On a shared machine set `COMPOSE_PROJECT_NAME`, `KNOWLEDGE_PUBLIC_URL`, `KNOWLEDGE_IDP_PORT`, `KNOWLEDGE_PG_PORT`, `KNOWLEDGE_ES_PORT` and `KNOWLEDGE_ENCODER_PORT` to a separate project and free loopback ports in all terminals before setup.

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
.venv/bin/python -m scripts.knowledge_sources "$KNOWLEDGE_DATA" --tokenizer "$KNOWLEDGE_MODEL_DIR/tokenizer.json" \
  --additional-sources ops/knowledge/finance/sources.json \
  --additional-sources eval/fixtures/evidence_release/sources.json
.venv/bin/python -m scripts.knowledge_pilot infra
.venv/bin/python -m scripts.knowledge_pilot init
```

The expected catalog has **35 documents and 397 chunks**. A checksum-pinned DeepSeek tokenizer estimates the local budget. The API reports actual usage per request.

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

Install the [k6 CLI](https://grafana.com/docs/k6/latest/set-up/install-k6/) on your path, or set `K6` to its executable. From the smoke-test terminal, use an empty output directory for each run. The runner sends six questions per minute and reopens each successful receipt. Compare completed, failed, dropped and P95 against the stored windows; model timing and answers can vary by machine.

```bash
OUT=$(mktemp -d "$KNOWLEDGE_DATA/load-XXXXXX")
.venv/bin/python -m scripts.knowledge_pilot exec -m scripts.knowledge_load \
  --phase answers --server-defaults --rounds 1 --seconds 300 --per-minute 6 \
  --workload eval/fixtures/knowledge_cross_load.json --out "$OUT"
```

To stop the demo, interrupt the API and encoder in their terminals. From the setup terminal, stop the project's containers with `KNOWLEDGE_REALM="$KNOWLEDGE_DATA/realm.json" docker compose -f ops/knowledge/compose.yml stop`. The indexed fixture remains in its volumes.

## How it works

- **Ingestion** — pinned Markdown and born-digital PDF → chunks linked to original lines or page regions → cached embeddings → PostgreSQL outbox → verified Elasticsearch generation → atomic publication.
- **Question** — OIDC session → permission-scoped dense retrieval → evidence budget → DeepSeek JSON chat reader → verbatim citations and a private answer receipt. Search also supports BM25 and reciprocal rank fusion.
- **Reopen** — check current library and document access, withdrawal and active revision for every model input before returning a receipt or source.

## Reader acceptance

The final DeepSeek reader passed the handoff regression **8/8** after the initial API implementation missed the initiating role in all eight trials. Both DeepSeek versions passed **6/6** fresh smoke questions. The final five-minute run at six scheduled arrivals per minute recorded **30 completed, zero failed, zero dropped**, with a **2.68 s P95** for submitting an answer and reopening its receipt. A separate clean clone rebuilt all 397 embeddings and repeated the same checks. Its five-minute window completed 30/30 with zero drops and a 2.13 s P95. [Clean-checkout run](eval/results/knowledge/deepseek/clean-checkout/run.json)

These numbers apply to this fixture and the recorded windows.

The handoff regression checks both participants’ actions and citations. Six fresh questions exercise supported facts and abstentions. The runner uses ordinary OIDC sessions, verifies citations against the original spans and reopens each receipt.

```bash
export KNOWLEDGE_PUBLIC_URL="${KNOWLEDGE_PUBLIC_URL:-http://127.0.0.1:18965}"
OUT=$(mktemp -d)
.venv/bin/python -m scripts.knowledge_pilot exec -m scripts.knowledge_reader_budget handoff --after-url "$KNOWLEDGE_PUBLIC_URL" --out "$OUT"
.venv/bin/python -m scripts.knowledge_pilot exec -m scripts.knowledge_deepseek_check run --out "$OUT"
.venv/bin/python -m scripts.knowledge_deepseek_check verify --out "$OUT"
```

Use `--out "$OUT/load"` in the five-minute k6 command above to include load acceptance. Verify the committed results offline with `.venv/bin/python -m scripts.knowledge_deepseek_check verify --out eval/results/knowledge/deepseek/accepted --require-load`.

[Current DeepSeek runs](eval/results/knowledge/deepseek) · [Retrieval architecture](docs/knowledge-cross.md#architecture-and-trade-offs) · [Evidence-selection experiments and interview material](docs/knowledge-evidence-release.md) · [Independent grounding evaluation](docs/knowledge-grounding-profile.md)

Historical reports in the other evidence directories used a retired reader. Their answer quality, token counts and latency describe those runs only. The historical records retain their measurements. Retired provider names and executable source bundles have been removed from this checkout.

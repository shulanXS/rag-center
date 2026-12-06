# Employee knowledge across teams

For the current cross-department portal, mixed-format import and itemized reader, use the [mixed-format implementation and acceptance guide](knowledge-cross.md). This page preserves the GitLab-only benchmark and setup for its dependencies.

The original employee portal searches pinned GitLab Support and Reliability documentation. Employees can ask the same question from different access groups, see the facts their sources support and open each cited line. The English corpus comes from two projects at one organization. The access groups and employee accounts are local fixtures.

## Run from a checkout

Use Linux or WSL2 with Docker Compose, uv, Ollama and a local k6 binary. Run commands from the repository root. The app listens on 127.0.0.1. The default local ports are 18965 (API), 18966 (OIDC), 18967 (PostgreSQL), 18969 (Elasticsearch), 18870 (encoder) and 11434 (Ollama).

```bash
uv sync --locked --extra dev
export KNOWLEDGE_DATA=/tmp/rag-knowledge
export KNOWLEDGE_MODEL_DIR="$KNOWLEDGE_DATA/model"
export ENCODER_ENV=/tmp/rag-knowledge-encoder
uv venv "$ENCODER_ENV" --python 3.11
uv pip install --python "$ENCODER_ENV/bin/python" --index-url https://download.pytorch.org/whl/cpu 'torch==2.8.0+cpu'
uv pip install --python "$ENCODER_ENV/bin/python" 'sentence-transformers==5.1.2' 'transformers==4.57.1' httpx
.venv/bin/python -m scripts.knowledge_assets encoder "$KNOWLEDGE_DATA"
.venv/bin/python -m scripts.knowledge_assets reader "$KNOWLEDGE_DATA"
.venv/bin/python -m scripts.knowledge_sources "$KNOWLEDGE_DATA" --tokenizer "$KNOWLEDGE_MODEL_DIR/tokenizer.json"
ollama pull qwen2.5:latest
.venv/bin/python -m scripts.knowledge_pilot infra
.venv/bin/python -m scripts.knowledge_pilot init
```

Start the encoder in a terminal with the same environment. In another terminal import the catalog and start the API. Keep Ollama running on port 11434. Compare the reader digest and tokenizer checksum with the recorded manifest when replaying model measurements. The first-party model tag can change. The recorded run used Qwen2.5 7.6B Q4_K_M and BGE-small-en-v1.5 on four CPU threads. [Machine and model manifest](../eval/results/knowledge/release/manifest.json)

```bash
"$ENCODER_ENV/bin/python" -m scripts.knowledge_encoder
```

```bash
.venv/bin/python -m scripts.knowledge_pilot import
.venv/bin/python -m scripts.knowledge_pilot serve
```

Open <http://127.0.0.1:18965>. Sign in as `employee` for Support or `hr` for both libraries. The fixture password is `demo-<username>-only`. The reviewer account name is inherited from the local identity fixture. Swagger is available at `/docs`. The API uses an authenticated cookie and checks the Origin on writes. [Local realm fixture](../ops/knowledge/realm.json)

### Run the API image on Linux

After initializing and importing the local fixture, use Linux host networking to reach the loopback backing services. Run one API on the registered callback port. The image contains the API and the outbox worker. Downloaded models and source data live outside it.

```bash
docker build -t employee-knowledge:local .
docker run --rm --network host --user "$(id -u):$(id -g)" -v "$KNOWLEDGE_DATA:/data:ro" employee-knowledge:local
```

On Docker Desktop with host networking enabled and inference running in WSL, add `-e KNOWLEDGE_ENCODER=http://host.docker.internal:18870/embeddings -e KNOWLEDGE_OLLAMA_URL=http://host.docker.internal:11434` before the image name. To run the worker, append `python -m app.knowledge.index worker` to the Docker command.

Set `DATABASE_URL`, `ELASTICSEARCH_URL`, `KNOWLEDGE_ENCODER`, `KNOWLEDGE_OLLAMA_URL`, `KNOWLEDGE_PUBLIC_URL` and `KNOWLEDGE_ISSUER` when using different hosts. The local realm uses synthetic employee accounts. The API accepts unexpired pre-cutover sessions. New logins use a service-specific cookie, allowing both local portals to retain their own browser session.

## Retrieval and publication

- **Import.** The Git repository, full commit and file checksum identify every original. The Markdown parser retains short sections, the heading hierarchy and raw line/column offsets. The encoder sees a title and structural prefix in addition to the text. A split table or list can carry the original header or parent line into the reader. The generation digest covers the catalog and embedding revision. To add a source, add its repository, pinned commit and path to the manifest and its verified SHA-256 to the companion file. [Source list](../ops/knowledge/sources.json) · [Original-file checksums](../ops/knowledge/sources.sha256.json)
- **Publish.** A content and model hash reuses embeddings. A PostgreSQL transaction records immutable chunk rows and a pending projection. The publisher writes a separate Elasticsearch index for each generation using no-op-detecting upserts in batches, refreshes it and checks total cardinality, chunk identity, body hash and scope against the authoritative rows before changing the active generation. A failed projection preserves the previous generation. Repeated imports still verify and project the snapshot. The measured savings concern embedding computation. [Index and outbox](../app/knowledge/index.py)
- **Retrieve.** OIDC resolves an employee subject. Exact pgvector search and Elasticsearch BM25 receive the same document access and revision scope. The ranked IDs are resolved to canonical text in PostgreSQL. Candidate depth is 20, RRF sums the reciprocal ranks from both lists with k=60 and the reader considers the first eight chunks. Exact vector search at 306 chunks keeps ranking experiments reproducible. ANN tuning calls for a larger measured collection. [Query path](../app/knowledge/service.py) · [pgvector](https://github.com/pgvector/pgvector)
- **Answer.** The Qwen tokenizer budgets up to 2,000 evidence tokens. The reader selects numbered source spans through a JSON schema. The API returns verbatim lines, a disposition, model token use and an owner-scoped receipt. The bounded candidate can perform two separate searches and reader calls on an explicitly compound question, each with 995 evidence tokens. On a single question it can make one follow-up search only after a partial answer identifies missing evidence. A follow-up can consume a second context window. [Reader implementation](../app/knowledge/service.py)
- **Reauthorize.** The service records every chunk sent to the reader. It locks the authority record while handing input to Ollama and releases it after the first streamed model frame. A change that commits during subsequent generation is checked again before the receipt is written. Reopening an answer or source checks current eligibility. This protocol can delay revocation during model admission. It cannot retract text already delivered to a client. [Authorization rehearsal](../eval/results/knowledge/release/drills.json)

Use the outbox worker when running unattended or explicitly drain the pending publication after recovery. Run administrative drills on the isolated fixture database with the worker stopped so the recovery test controls the delivery sequence.

```bash
P=.venv/bin/python
$P -m scripts.knowledge_pilot exec -m app.knowledge.index worker
# One-shot recovery in place of the worker
$P -m scripts.knowledge_pilot exec -m app.knowledge.index drain
```

## Reproduce the evidence

Use a fresh output directory for each experiment. The development and holdout TSV files name required facts by stable source line, including alternative lines. Their labeled documents are disjoint. Holdout contains 12 terminology, 12 paraphrase, 12 cross-document, six partial and six unavailable-answer questions. Both production reader arms see identical identity and source versions. Gold-source and empty-context runs isolate reader decisions and the empty-input guard. The latter terminates before model inference. [Rubric](../eval/fixtures/knowledge_protocol.md) · [Holdout judgments](../eval/fixtures/knowledge_holdout.tsv)

```bash
P=.venv/bin/python
OUT=/tmp/knowledge-replay
mkdir -p "$OUT"
run() { "$P" -m scripts.knowledge_pilot exec -m "$@"; }
run scripts.knowledge_drills --out "$OUT/drills.json"
run scripts.knowledge_eval rank dev --out "$OUT/dev-rank.jsonl"
$P -m scripts.knowledge_assets reranker /tmp/rag-knowledge
run scripts.knowledge_eval reader dev --arms dense bm25 bm25-ce dense+1 gold empty --out "$OUT/dev-reader.jsonl"
run scripts.knowledge_eval rank holdout --out "$OUT/holdout-rank.jsonl"
run scripts.knowledge_eval reader holdout --arms dense dense+1 gold empty --out "$OUT/holdout-reader.jsonl"
run scripts.knowledge_results blind "$OUT"
# Complete the blind review and save blind/review.json before aggregating.
run scripts.knowledge_results summary "$OUT"
```

A blinded review uses only `blind/cards.jsonl` and records one judgment per card. Identical answer texts for the same question share a card. The summary joins the frozen judgments to the arm key. The recorded assessor was Codex, which also worked on the implementation. These data support a reproducible local comparison. Independent employee or human relevance judgments would be needed for an external validity claim. [Blinded assessments](../eval/results/knowledge/release/blind/review.json)

Install k6 v2.4.0 for Linux amd64 and set `K6` to the absolute executable path. The benchmark records HTTP connection blocking, model tokens, offered load, dropped iterations, successful rereads and latency by question type. Each cell has a fresh OIDC login, warm-up, five minutes of constant arrivals and three repeats. A successful refusal counts as a completed request. Answer correctness is evaluated separately. Send traffic to one local profile at a time. [Load generator](../scripts/bench/knowledge_arrivals.js) · [k6 release](https://github.com/grafana/k6/releases/tag/v2.4.0)

```bash
export K6=/tmp/rag-knowledge/k6
run scripts.knowledge_manifest --out "$OUT/manifest.json"
run scripts.knowledge_load --out "$OUT/load-dense"
run scripts.knowledge_load --phase answers --supplement --out "$OUT/load-bounded"
.venv/bin/python -m pytest -q tests/test_knowledge_rag.py
```

## Open-source comparison

Onyx already implements application connectors and source synchronization. Its source permission synchronization is an Enterprise Edition capability. The public harness shows exactly which authorized facts reached the model and which outputs fail after an access or source change. A same-corpus, same-model comparison would be needed to claim better answer quality or capacity than Onyx. The MiniLM experiment uses the standard retrieve-then-rerank design. Its development results determine whether it earns a place in the service. [Onyx connectors](https://docs.onyx.app/overview/core_features/connectors) · [Sentence Transformers retrieve and rerank](https://www.sbert.net/examples/sentence_transformer/applications/retrieve_rerank/README.html)

## Archived GitLab-only quality and interview evidence

The released evaluation corpus has 18 pinned documents and 306 chunks. The holdout contains 42 questions with documentary answers or partial answers, comprising 65 required facts, plus six questions whose answers are unavailable. For nDCG@10 a chunk is relevant if it contains at least one full labeled line. The following counts use the same 20-candidate limit and 2,000-token evidence budget. [Per-question rankings](../eval/results/knowledge/release/holdout-rank.jsonl)

| Retriever | Required facts retrieved @20 | Required facts packed | nDCG@10 |
|---|---:|---:|---:|
| BM25 | 63/65 | 50/65 | 0.7838 |
| Exact dense | 61/65 | 52/65 | 0.7770 |
| Within-pass RRF | 64/65 | 57/65 | 0.8635 |

On the fixed holdout, strict source anchors plus disposition passed on 23/48 for the dense baseline and 28/48 for the bounded candidate. In the single-assessor blinded review, the counts were 24/48 and 30/48. Eight questions improved and two regressed. Both rejected all six questions about unavailable information. The blinded cross-document score was 1/12 for the baseline and 7/12 for the bounded candidate. Gold evidence yielded 30/48 strict passes and empty context yielded 6/48. The labeled-lines condition exposes errors in the reader and in the treatment of surrounding context. It measures the reader on one specific input construction. RRF's held-out retrieval lead suggests a future experiment that would need fresh held-out questions. Development selection excluded it from the final reader comparison. [Locked release candidates](../eval/results/knowledge/release/decision-before-holdout.json) · [Held-out outputs](../eval/results/knowledge/release/holdout-reader.jsonl) · [Score calculation](../eval/results/knowledge/release/summary.json)

A reproducibility check found that term filtering within a shared Elasticsearch index let other generations affect BM25's corpus statistics. The corrected publisher isolates each generation physically, verifies document count and uses a stable tie-break. Replaying all 80 questions preserved every dense top-20 list. The held-out reader arms both use dense retrieval. The earlier shared-index ranking files are retained for comparison. [Rank replay](../eval/results/knowledge/release/lexical-validation.json)

Archived outputs support exact rescoring. Fresh local inference can select different lines even with the recorded seed and temperature. A single authoring and evaluation team and a sequential baseline-then-candidate load schedule limit generalization.

The earlier handbook used different documents and labels. Its replay commands are in the [frozen checkout](../README.md#evidence). All deltas above compare new-service arms on identical questions. Business value here is the ability to verify a cross-team handoff, retract stale evidence and measure failures with a reproducible workload. The project has no measured workplace adoption or employee time savings.

| Engineering result | English résumé bullet | Likely interview follow-up |
|---|---|---|
| Versioned publication | Built a revision-aware ingestion pipeline for 306 Markdown chunks using PostgreSQL, pgvector and Elasticsearch. A forced projection outage preserved the previous snapshot, and replay indexed a one-chunk edit with one new embedding. | Why can two stores disagree? Show the transaction that persists pending work, a failed projection, validation against PG and the active-pointer switch. Explain why a no-change import can still reproject ES. |
| Retrieval and reader evaluation | Built a source-line evaluation harness for 80 questions across Support and Reliability. In a blinded single-AI review of 48 held-out questions, bounded retrieval and reading passed 30 cases versus 24 for single-pass retrieval. | What did the evaluator see? Open a repaired case and a regression. Explain why the strongest held-out retrieval score did not select the reader serving path. |
| Authorization | Enforced employee access in both retrieval branches and at model handoff, answer publication and receipt replay. Verified that revoking an uncited input blocked access to its saved answer. | Trace revocation before and after the first model frame. Describe which transactions block, what is rechecked and which bytes may already have reached a client. |
| Serving and load | Ran 27 five-minute constant-arrival k6 trials on one workstation. At 0.5 QA requests/s, single-pass completed 452 requests across three trials with zero drops, while the bounded candidate dropped six and exceeded its compound-question latency budget. | Show three repeats at one offered rate. Explain why a correct refusal is a successful request for availability and a separate observation for quality. |

Cross-document correctness is the hardest slice. Under the strict anchors the baseline passed 1/12 and the bounded candidate passed 5/12. The reader sometimes returns irrelevant surrounding lines or marks a fully supported answer partial. Exact quotations make those errors auditable; the quality table measures the errors explicitly.

## Release decision and serving measurements

**The employee default is single-pass dense retrieval.** The bounded candidate passed the quality and authorization checks. At 0.5 offered QA requests/s it exceeded both latency limits and dropped six arrivals. The API retains the explicit `supplement: true` experiment. For the two-group handoff rehearsal, send `Which Slack command declares an engineering incident and how should Support hand over an ongoing account escalation?` with that flag. The reviewer can cite incident declaration and shift handoff, while the Support employee receives a partial answer. [Rehearsal output](../eval/results/knowledge/release/drills.json)

| Endpoint and configuration | Offered requests/s | Completed | Failed tasks | Dropped arrivals | p95 for each 5-minute round (seconds) |
|---|---:|---:|---:|---:|---|
| Search · dense | 1 | 901 | 0 | 0 | 0.045 / 0.042 / 0.044 |
| Search · dense | 2 | 1802 | 0 | 0 | 0.309 / 0.235 / 0.043 |
| Search · dense | 5 | 4495 | 0 | 6 | 0.028 / 0.039 / 0.048 |
| Answers · dense | 0.1 | 93 | 0 | 0 | 2.852 / 2.962 / 2.795 |
| Answers · dense | 0.25 | 227 | 0 | 0 | 2.739 / 2.777 / 2.678 |
| Answers · dense | 0.5 | 452 | 0 | 0 | 6.216 / 3.163 / 8.954 |
| Answers · bounded | 0.1 | 92 | 0 | 0 | 3.151 / 3.293 / 3.201 |
| Answers · bounded | 0.25 | 226 | 0 | 0 | 2.992 / 3.062 / 3.237 |
| Answers · bounded | 0.5 | 444 | 0 | 6 | 25.785 / 26.125 / 24.989 |

For ordinary questions the bounded-to-single-pass ratios of median per-round p95 were **1.08×, 1.10× and 2.41×** at 0.1, 0.25 and 0.5 requests/s. For compound questions they were **1.15×, 1.11× and 4.13×**. The budgets were 1.2× and 2× respectively. Each round used the same six-question workload with a fresh login and warm-up. The local acceptance script counts successful and unsuccessful answer dispositions separately from failed requests. [18 baseline trials](../eval/results/knowledge/release/load-dense) · [9 bounded trials](../eval/results/knowledge/release/load-bounded) · [Release gate and paired quality results](../eval/results/knowledge/release/summary.json)

The 27 retained windows comprise 135 measured minutes. A lexical-isolation check ran between completed search windows. The interrupted preliminary windows are excluded. The bounded arm was timed after verifying that a follow-up search can reuse the authorization transaction's database connection with a pool size of one. That regression uses real PostgreSQL and retrieval with a deterministic reader stub to trigger a follow-up. The quality and load experiments use the real Ollama reader. [Publication, access and single-connection drills](../eval/results/knowledge/release/drills.json)

Run the current PostgreSQL-backed suite with `TEST_DATABASE_URL="$DATABASE_URL" .venv/bin/python -m pytest -q` after setting the connection to a disposable database. To replay the browser, run `uv run --with playwright python -m playwright install chromium`, then `uv run --with playwright python -m scripts.knowledge_browser --out "$OUT/browser.json"` with the fixture API running.

The archived pre-cutover regression run passed **434 tests** with real PostgreSQL and the legacy IK-enabled Elasticsearch test dependency. Chromium verified OIDC sign-in, the employee answer page, the source line and the pinned link to the complete file. The wheel also loaded the employee API and page with the repository's scripts hidden. [Browser checks](../eval/results/knowledge/release/browser.json)

# Employee knowledge across departments and formats

The portal answers employee questions against a versioned set of accessible documents. A reviewer can open each conclusion alongside its source. One development question asks both the FY2025 standard CONUS meals rate and how a complimentary hotel meal affects per diem. The answer needs the rate from the GSA bulletin PDF and the rule from a different Markdown source. An invoice balance requires a personal record outside this corpus and should be left unanswered.

## Architecture and trade-offs

```mermaid
flowchart LR
    Manifest[Source manifest and pinned originals] --> Parse[Markdown blocks or PDF regions]
    Parse --> PG[(PostgreSQL with pgvector)]
    PG --> Outbox[Pending generation]
    Outbox --> ES[(Elasticsearch)]
    ES --> Verify[Check IDs, scopes and text hashes]
    Verify --> Active[Promote active generation in PG]
    User[Employee with OIDC session] --> Retrieve[Search active, authorized documents]
    PG --> Retrieve
    ES -. BM25 or RRF .-> Retrieve
    Retrieve --> Pack[Pack evidence under token budget]
    Pack --> Guard[Authorize all model inputs]
    Guard --> Reader[Local structured reader]
    Reader -. One documentary gap in candidate profile .-> Retrieve
    Reader --> Receipt[Recheck inputs and save owner-only receipt]
    Receipt --> View[Re-authorize on reopen or source view]
```

| Original design | Current implementation | Evidence to inspect |
|---|---|---|
| GitLab paths and Markdown line numbers defined a document | Each source supplies a stable key, revision, checksum and library. Blocks map to original lines in Markdown or page/region coordinates measured from the top left in PDF points. Table regions carry column headings, row and cell boxes and adjacent notes. | [Import](../scripts/knowledge_sources.py) · [PDF extraction](../scripts/knowledge_pdf.py) |
| Library access applied to every document in it | Employees need an active identity, a library grant, an active revision and membership in any document allowlist. Dense scope is enforced in PostgreSQL. BM25 receives the exact permitted library/document pairs. Its IDs resolve back to PostgreSQL. | [Scope and model admission](../app/knowledge/service.py) · [Document restrictions](../app/knowledge/permissions.py) |
| The extractor selected quoted lines and used English conjunctions to split compound questions | A structured reader returns a status, conclusion and reference IDs for each requested item. The API resolves IDs against evidence actually supplied to the model. The private receipt records every input chunk, including unused chunks. | [Reader](../app/knowledge/reader.py) · [Employee API](../app/knowledge/api.py) |
| A request flag could enable extra work | The employee profile serves single-pass dense retrieval. An independently configured loopback profile can spend at most one extra search on a concrete documentary gap. An ordinary client flag cannot turn it on. | [Frozen decision protocol](../eval/fixtures/knowledge_cross_protocol.md) |

Keep the existing PostgreSQL transaction, generation outbox, immutable search projection, per-content embedding cache, OIDC and local model. PostgreSQL authorizes the model input under a shared lock through the first streamed model frame. Revocation waits at that boundary. A final check covers all inputs when storing the answer and each time the owner reopens it. Publication commits a new active pointer after ES refresh, count, identifier, scope and body-hash checks. When a document moves between libraries in one publication, the destination inherits the intersection of its own and the departing document's restrictions.

The pinned BGE-small English encoder and quantized Qwen2.5 7.6B reader fit the workstation and keep model changes out of the retrieval experiment. Model selection for another language or document distribution needs its own evaluation. Exact vector ranking at 348 chunks supplies a repeatable reference. BM25, RRF and the development-only cross-encoder use mature retrieval patterns. With four development questions, all three online retrievers passed the strict source/status checks in single-pass mode. The cross-encoder added zero labeled facts to BM25's development evidence budget. The corpus offers little evidence for the extra serving dependency. [pgvector](https://github.com/pgvector/pgvector) · [Haystack rank fusion](https://docs.haystack.deepset.ai/docs/documentjoiner) · [Development ablation](../eval/results/knowledge/cross/ablation.json)

Onyx already provides connector synchronization, source metadata and enterprise permission sync. A connector-heavy deployment should evaluate that integration. This project demonstrates something directly inspectable in an interview: a per-question evidence trail, a denied history replay after withdrawal of an uncited input, and a reproducible local release decision. A head-to-head quality or capacity advantage would require a same-corpus comparison. [Onyx connectors](https://docs.onyx.app/overview/core_features/connectors)

## Local setup

Use the [Linux/WSL dependency setup](knowledge-rag.md#run-from-a-checkout) for uv, Docker, the pinned encoder, reader tokenizer and Ollama. In a fresh local acceptance environment configure the optional second API callback **before** initializing the realm. For an existing Keycloak realm, register the same callback and web origin through the realm administrator. The main API origin defaults to port 18965.

```bash
export PATH="$PWD/.venv/bin:$PATH"
export KNOWLEDGE_DATA=/tmp/rag-knowledge
export KNOWLEDGE_MODEL_DIR="$KNOWLEDGE_DATA/model"
export KNOWLEDGE_PUBLIC_URL=http://127.0.0.1:18965
export KNOWLEDGE_EVAL_URL=http://127.0.0.1:19078
python -m scripts.knowledge_pilot infra
python -m scripts.knowledge_pilot init
python -m scripts.knowledge_sources "$KNOWLEDGE_DATA" --tokenizer "$KNOWLEDGE_MODEL_DIR/tokenizer.json" \
  --additional-sources ops/knowledge/finance/sources.json
run() { python -m scripts.knowledge_pilot exec -m "$@"; }
EMP=34000000-0000-4000-8000-000000000001
HR=34000000-0000-4000-8000-000000000002
run app.knowledge.index restrict finance gsa/card "$HR"
run app.knowledge.index grant "$EMP" finance
run app.knowledge.index grant "$HR" finance
python -m scripts.knowledge_pilot import
python -m scripts.knowledge_pilot serve
```

Open the employee portal, sign in with the local employee or reviewer fixture, and submit the two-part question above. The reviewer also sees the travel card directive. `restrict LIBRARY DOCUMENT` with zero subjects denies everyone. `inherit LIBRARY DOCUMENT` restores library inheritance. Define restrictions before publishing a new restricted source. Preserve the document key when renaming it. The publisher also carries an existing restriction when the same stable key returns under another library after a published deletion.

The manifest pins two original GSA PDFs and three locally normalized, attributed Markdown excerpts. Their checksums identify the bytes actually indexed. The complimentary-meal excerpt uses the fixed 2024 CFR edition for the FY2025 development scenario after the original directive download returned 404. The development rate applies to travel from October 1, 2024 through September 30, 2025. The held-out card questions use the order dated January 17, 2023. The state-tax questions use the SmartPay pages marked updated July 1, 2026. Their revision date is not evidence of historical tax treatment in FY2025. [GSA bulletin](https://www.gsa.gov/system/files/FY25PerDiemBulletin.pdf) · [Florida source](https://smartpay.gsa.gov/smarttax/tax-information-by-state/florida/) · [Georgia source](https://smartpay.gsa.gov/smarttax/tax-information-by-state/georgia/)

In the format ablation the complete bulletin was re-encoded as Markdown, indexed separately with the same distractors, identity, model and reader settings. Its two development questions recovered the same required facts from both formats. An unrecognized continued table header fails before publishing the new catalog. Scanned pages require a separate OCR workflow. [Finance sources](../ops/knowledge/finance/sources.json) · [Continuation failure sample](../eval/results/knowledge/cross/continuation.json)

## Replay and release

Use independent output directories; the runner refuses to overwrite measurement windows. The release evaluation uses the same retriever and reader functions as the HTTP entry. Grants above are part of the fixture. The k6 workload uses a real local OIDC login, encoder and Ollama. Each answer timing includes submitting the question and reopening its receipt. Warm-up runs sit outside each window. The ACL interleaving and fault-injection drills use real PG/ES with a controlled reader response for deterministic scheduling.

```bash
export OUT=/tmp/knowledge-cross-replay
export K6=/tmp/rag-knowledge/k6
run scripts.knowledge_manifest --out "$OUT/manifest.json"
run scripts.knowledge_cross_eval dev --modes dense bm25 rrf --out "$OUT/dev.jsonl"
run scripts.knowledge_cross_eval holdout --modes dense --out "$OUT/holdout.jsonl"
run scripts.knowledge_cross_eval blind --out "$OUT/holdout.jsonl"
# In a separate terminal sharing the same database, data directory and issuer
KNOWLEDGE_PUBLIC_URL="$KNOWLEDGE_EVAL_URL" KNOWLEDGE_SUPPLEMENT_POLICY=on python -m scripts.knowledge_pilot serve
# In the benchmark terminal, with both servers available
run scripts.knowledge_cross_load --single-url "$KNOWLEDGE_PUBLIC_URL" --targeted-url "$KNOWLEDGE_EVAL_URL" --out "$OUT/load"
```

Freeze per-card grades in `$OUT/blind/review.json` before opening the key. Each card has a pass/fail, a reason and optional unsupported/refusal flags. Use the archived review to recompute the original release decision. For sweeps that change the worker behavior, reviewers grade new cards. Use a disposable database and unique ES prefix named with `drill` for the commands below. The database must already exist.

```bash
# Set DATABASE_URL to your disposable database and KNOWLEDGE_INDEX to its unique drill prefix.
run scripts.knowledge_cross_drills --out "$OUT/drills.json"
run scripts.knowledge_assets reranker "$KNOWLEDGE_DATA"
run scripts.knowledge_cross_ablation --tokenizer "$KNOWLEDGE_MODEL_DIR/tokenizer.json" \
  --reranker "$KNOWLEDGE_DATA/reranker" --reranker-python "$ENCODER_ENV/bin/python" --out "$OUT/ablation.json"
python -m scripts.knowledge_cross_results eval/results/knowledge/cross
```

Use `KNOWLEDGE_ANSWER_STYLE=extractive` to select the earlier quote reader under the current ACL checks. The legacy 24/48 and 30/48 scores belong to the archived GitLab-only benchmark. New registrations require a fresh holdout after tuning. This release demonstrates English Markdown and born-digital PDF on one workstation. Employee identity fixtures, a single automated reviewer and a small number of source families limit the conclusions. [Original benchmark](knowledge-rag.md#archived-gitlab-only-quality-and-interview-evidence) · [Machine, model and corpus manifest](../eval/results/knowledge/cross/manifest.json)

## Measured workload

Each row combines three five-minute, constant-arrival windows per profile. QA counts below give single-pass / targeted totals. Ratios compare targeted to single-pass using the median of each profile’s three p95 values. The retry p95 covers successful tasks that actually attempted a follow-up.

| Offered QA/s | Completed | Failed | Dropped | Ordinary p95 ratio | Compound p95 ratio | Retry attempts / new evidence | Retry p95 |
|---:|---:|---:|---:|---:|---:|---:|---:|
| 0.1 | 91 / 93 | 0 / 0 | 0 / 0 | 0.46 | 1.27 | 15 / 15 | 5.44 s |
| 0.25 | 215 / 224 | 0 / 0 | 12 / 1 | 0.16 | 0.19 | 38 / 38 | 6.34 s |
| 0.5 | 196 / 374 | 33 / 1 | 223 / 78 | 1.41 | 0.33 | 63 / 18 | 114.66 s |

| Offered searches/s | Completed | Failed | Dropped | Median window p95 |
|---:|---:|---:|---:|---:|
| 1 | 901 | 0 | 0 | 259.0 ms |
| 2 | 1,803 | 0 | 0 | 30.0 ms |
| 5 | 4,500 | 0 | 0 | 32.0 ms |

[All retained windows](../eval/results/knowledge/cross/load) · [Interrupted pairs and exclusion reasons](../eval/results/knowledge/cross/interrupted-load) · [Browser verification](../eval/results/knowledge/cross/browser.json) · [Final checks](../eval/results/knowledge/cross/verification.json)

## Local quality and interview evidence

The [recomputed release summary](../eval/results/knowledge/cross/summary.json) includes paired outcomes, missing measurement windows and the joint release decision.

The employee release keeps one dense retrieval and one itemized read. The candidate dropped a scheduled arrival in an uninterrupted 0.25 QA/s window. At 0.5 QA/s across three windows, single-pass completed 196 tasks, failed 33 and dropped 223 arrivals. The candidate completed 374, failed one and dropped 78. Ordinary-question p95 rose to 110.61 seconds from 78.30 seconds, a ratio of 1.41 against a limit of 1.20. k6 capped active VUs at 16. Tail latency covers completed tasks; unstarted arrivals and failed tasks are reported separately. [Candidate window](../eval/results/knowledge/cross/load/targeted/answers-15pm-2.json)

The frozen evaluation contains 32 new questions about two held-out source families. One automated assessor graded 58 unique, shuffled answer cards for 64 executions. A pass required an appropriate disposition, every necessary fact and supporting quotes. A missing item had to identify the employee's actual question. Results below include the successes on unanswerable questions. [Question and evidence labels](../eval/fixtures/knowledge_cross.json) · [Blind grades and reasons](../eval/results/knowledge/cross/blind/review.json)

| Outcome | Single pass | Targeted policy |
|---|---:|---:|
| Complete, correct answers | 20/32 | 22/32 |
| Single fact / cross-document / conditional | 5/8 · 6/8 · 4/8 | 5/8 · 7/8 · 5/8 |
| Partly answerable / unavailable | 4/4 · 1/4 | 3/4 · 2/4 |
| Required facts at rank 20 / in first prompt / cited, out of 38 | 38 / 35 / 30 | 38 / 32 / 30 |
| Conclusions grounded in their attached quotes | 30/32 | 31/33 |
| Answers with an unsupported assertion / incorrect refusal | 2 / 6 | 2 / 5 |
| Prompt / generated tokens reported by Ollama | 53,561 / 2,372 | 49,146 / 2,774 |

The targeted profile found new evidence in all 14 attempted follow-ups. Three questions improved and one regressed. On question 16, a quoted table row supported requesting payment after 46 days. The single-pass answer also asserted immediate suspension, which the row did not establish. On question 25, both versions recovered the hotel fee, but the candidate labeled the unknown personal balance only “missing”. The day-45 improvement on question 17 came from the shorter first pass and used no follow-up. Across the 32 questions the candidate consumed 4,013 fewer total tokens; it reserved part of its first prompt for a possible second pass. A marginal cost per additional lookup would require an additional matched first-prompt control. [Paired traces](../eval/results/knowledge/cross/holdout.jsonl)

| Engineering work | Résumé bullet | Interview question and defense |
|---|---|---|
| Citable ingestion | Built a versioned ingestion pipeline for 23 English documents across three employee libraries, linking 348 searchable chunks to Markdown source lines or PDF page regions and table rows. | How do you know a number belongs to the right row? Open the original page and highlight the row and header. Show the separately indexed same-content format control and a rejected continuation with no verifiable header. |
| Publication and recovery | Implemented and fault-tested atomic catalog publication across PostgreSQL and Elasticsearch; a projection outage preserved the prior snapshot, and replay of a one-chunk edit required one new embedding. | What happens if indexing fails after the database commits? Demonstrate the pending outbox, independent physical generation, validated promotion and cache hit on repeat import. |
| Retrieval authorization | Enforced library and document permissions in dense, lexical and fused retrieval, and verified across three local identities that revoking an uncited model input invalidated a saved answer. | Why protect an uncited document? It can still influence generated text. Demonstrate a Florida document withdrawal, a rejected receipt reopen and denial of direct access to the PDF page and bytes. |
| Itemized answer generation | Implemented an itemized RAG reader with source-bound citations and partial answers; single-pass retrieval surfaced all 38 labeled facts in the top 20, while the reader grounded 30 of 32 asserted conclusions on the local holdout. | Why can perfect candidate coverage still yield only 20 complete answers? Inspect packing, requested conditions and the day-46 claim against its actual quote. An allowed reference ID establishes provenance; claim support needs separate review. |
| Evaluation and release | Built a paired RAG evaluation harness with blinded grading and authenticated k6 replay; kept follow-up retrieval disabled after it improved 20/32 to 22/32 correct answers but dropped 78 scheduled arrivals at 0.5 QA requests/sec. | Which fixes truly needed a follow-up? Open the paired rows, count actual model calls, and compare the quality gain against failures, dropped arrivals and the ordinary/compound p95 limits at each offered rate. |

The initial six-question traffic mix produced zero retries in its first five-minute candidate window. Before comparing capacity, two paraphrases were replaced with exact development prompts and the formal matrix restarted. The original workload and both preliminary windows are retained separately. A Windows standby interval also interrupted a matched pair. To continue that workload after interruption, repeat the same load command with `--resume`. k6 count divided by counter rate gives the elapsed run time. A five-minute window with 130 seconds of grace cannot legitimately span hours. The resume command archives both members of such a pair and repeats the measurement. Ordinary slow responses, timeouts and dropped arrivals remain in the gate. [Load registration](../eval/results/knowledge/cross/load-manifest.json) · [Preflight](../eval/results/knowledge/cross/preflight-load)

Numbers refer to public source fixtures, local hardware and the recorded evaluator. Business value here is an employee's ability to verify a multi-policy answer and a publisher's ability to withdraw sensitive material. Actual adoption, time saved and production traffic require evidence from a real deployment.

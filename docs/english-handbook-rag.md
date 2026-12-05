# English employee handbook RAG

An employee can ask a procedural question, supply missing information and reopen the original passage. The local portal is at [127.0.0.1:18865](http://127.0.0.1:18865). Use `employee` with `demo-employee-only` in the isolated realm. These are synthetic accounts. The service searches a fixed public snapshot of the GitLab Handbook. It has no access to employee bookings, claims, payroll or approval records.

Try “I lost my receipt for a work trip. What should I attach, and when should I expect reimbursement?” The service retrieves the document requirements, asks which employment situation applies, and accepts “I am an employee of GitLab Inc.” as a follow-up. The answer preserves the policy's conditions for the seven-business-day timeline. Chromium verified sign-in, clarification, follow-up, receipt recovery on refresh and opening the source. [HTTP acceptance](../eval/results/handbook_en/acceptance.json) · [Chromium run](../eval/results/handbook_en/browser.json)

## Scope and component choices

The earlier hotel flow fetches a known policy code and runs a decision table. Keep it for deterministic eligibility rules. It cannot establish ranking quality across documents. The employee portal now retrieves from the authorized corpus for each English question. An employee can find the required form, check an entity-specific timeline and reopen the exact text supporting each part.

| Engineering problem | Component and decision |
| --- | --- |
| Exact form names and employee paraphrases retrieve different passages | Reuse Elasticsearch's English BM25, Sentence Transformers and exact pgvector cosine search. With 729 sections a full vector scan is cheap enough to benchmark directly. |
| Enterprise source synchronization | Onyx already provides connectors that synchronize external data. Its documentation assigns source permission synchronization to its Enterprise Edition. A fixed public snapshot gives this experiment reproducible relevance judgments. A same-corpus head-to-head comparison would be needed to claim a product advantage. [Onyx connector documentation](https://docs.onyx.app/overview/core_features/connectors) |
| Ranking and evaluation | Reuse the retrieval kernel and reciprocal rank fusion. Use BEIR's official qrels and standard IR metrics for the public check. Sentence Transformers supports a cross-encoder if candidate ordering becomes the measured bottleneck. [BEIR](https://github.com/beir-cellar/beir) · [Sentence Transformers](https://www.sbert.net/examples/sentence_transformer/applications/retrieve_rerank/README.html) |

## Request and evidence flow

1. The importer takes Markdown from a fixed commit, excludes three redirect stubs and stores 729 source sections from 24 substantive pages. It preserves line numbers and section headings. The demo uses a common snapshot date for testing eligibility. Source commits and policy effective dates are separate concepts.
2. The authenticated employee API computes eligible revisions for the subject and date. Elasticsearch BM25 and exact pgvector cosine search use the same authorized document IDs. BGE-small-en-v1.5 runs locally at its native 384 dimensions. A dedicated database keeps this projection separate from the earlier 1,536-dimensional project data.
3. The serving vector index includes the document title and section heading in the text sent to the encoder. It builds a new generation before atomically changing the active generation. A search hit nominates a chunk ID. PostgreSQL supplies the authoritative text and checks current membership, revision and generation. A separate source read rechecks access.
4. Explicit compound questions can generate up to two searches. For each part, the reader gets up to five authorized sections, including the next section of the best match when available. The local Qwen model selects source lines by ID. The server renders their exact text, computes offsets and can ask for a missing employee fact. Its answer and all supporting revisions are bound to the employee's receipt. The hotel decision table remains available in its separate pilot.

Twenty-three access checks exercise employee and reviewer visibility, both retrieval branches, fusion, withdrawal while Elasticsearch still contains the item, serialized model input, reopening expired and withdrawn originals over HTML and JSON, expired receipts by ID or idempotency key, and an in-flight generation change. An English revision must be effective both on the requested date and on the current UTC date. The tests use a separate library and synthetic memberships. The source and receipt probes used the live loopback HTTP service. A separate Chromium journey exercised real OIDC sign-in. [Access results](../eval/results/handbook_en/access.json) · [Serving code](../app/policy/handbook_api.py) · [Reader](../app/policy/handbook_reader.py)

## Which changes helped?

All employee cases were constructed for this project. The tests used one machine and no independent employee participants. For the first experiment, 24 English development tasks and 36 reserved tasks were grouped by subject matter. The reserved suite included the previously specified lost-receipt acceptance example. Retrieval metrics use only the 20 development and 31 reserved tasks with authorized evidence. The five reserved personal-record requests are evaluated for abstention.

| Experiment | BM25 | Dense | RRF |
| --- | ---: | ---: | ---: |
| Original body-only index, reserved employee nDCG@10 | .7185 | .9315 | .8468 |
| Same questions, macro Recall@20 | .8548 | .9839 | .9839 |
| SciFact, 300 public test queries, 5,183 documents, nDCG@10 | .6826 | .7127 | .7268 |
| Heading-aware index, 10 additional labeled employee tasks, single-query nDCG@10 | .8458 | .7275 | .8885 |

The default was selected using the development set. Relaxing the inherited English BM25 term-match requirement from 50% to one matching term took empty results from 7/24 to 0/24. Development Recall@20 increased from .400 to .825. For example, the welcome-gift exchange question yielded 0 candidates under the inherited rule and 20 under the revised rule. The saved analyzer output and outbound query clauses reproduce both candidate counts for all 24 questions. [Lexical diagnostic](../eval/results/handbook_en/lexical.json) Dense placed every required development section in the first five. A cross-encoder had no missing top-five evidence to recover on that set. The reserved RRF-minus-dense nDCG@10 difference was −.0847. Its paired interval, resampling the five source families, was [−.1091, −.0149]. Five families limit generalization. The public benchmark and subsequent small set favor fusion. Each experiment retains its own denominator. [Development before](../eval/results/handbook_en/dev.json) · [Development after](../eval/results/handbook_en/dev_tuned.json) · [Reserved rankings](../eval/results/handbook_en/test_rank.json) · [SciFact rankings](../eval/results/handbook_en/scifact.json)

Reducing the approximate chunk target from 145 to 75 words increased chunks from 729 to 1,000. Development dense nDCG@10 went from .8278 to .8244. The larger chunks stayed. Source boundaries follow Markdown lines. Long table rows can exceed the target. The BGE encoder has a 512-token input limit. A tokenizer audit found five heading-plus-body sections over that limit and two chunk boundaries inside long tables. An isolated token-bounded candidate carries table headers and list introductions into retrieval text and preserves original offsets. Its 735 sections all fit the encoder (maximum 510 tokens). On 20 labeled development questions, both heading-aware layouts retrieved all source lines at 20 and covered every required line in the first five on 19/20 tasks. The separate PostgreSQL/Elasticsearch candidate also ran through the normal retrieval API functions. Its dense path reached .8797 development nDCG@10 and covered all required sections at five on 19/20 labeled tasks. The published 729-section baseline is the one used for the formal service benchmark. [Physical candidate run](../eval/results/handbook_en/bounded_dev.json) [Chunking comparison](../eval/results/handbook_en/chunking.json) · [Token-bounded comparison](../eval/results/handbook_en/token_layout.json)

### What retrieval scores missed

The first reader generated a statement plus an exact supporting quotation. From actual retrieved context, 19/31 answerable tasks received complete, supported answers. With the expected source sections supplied, the same model achieved 22/31. With empty context, it achieved 0/31. In the actual-context run it produced 49 cited claims, of which 35 were supported by the cited text. It also incorrectly abstained on 5/31 answerable tasks. It returned the designated insufficient response on 0/5 personal-record requests. One answer asserted a claim had been denied even though the cited document only described a procedure. A valid string offset did not establish entailment. Codex applied the prewritten rubric to cards with the retrieval condition removed. This is an assistant assessment, with no independent human grader. [Three-way replay](../eval/results/handbook_en/test_answers.json) · [Individual decisions](../eval/results/handbook_en/review_labels.json) · [Totals](../eval/results/handbook_en/review_summary.json)

That failure motivated source-line selection. The compound receipt problem also motivated heading-aware indexing and separate searches for explicit questions. After freezing 12 additional tasks, the revised employee API completed 10/12 against their prewritten expectations (8/10 tasks with policy evidence and 2/2 standalone requests for unavailable personal data). A generation-free replay of the same request serializer confirmed that every required original line was sent in the model request on all 10 evidence-bearing tasks. The reader omitted the volunteer-program owner in one compound question and the preferred supplier payment method in another. Quotations can still be verbose or irrelevant. Each part allows up to five sections, so a two-part task can use twice the context of a single query. The two sets of QA scores use different tasks and support no before-and-after percentage claim. [Fresh HTTP outputs](../eval/results/handbook_en/followon.json) · [Context traces](../eval/results/handbook_en/followon_rank.json) · [Rubric decisions](../eval/results/handbook_en/followon_review.json) · [Claim-status regression](../eval/results/handbook_en/personal_record_regression.json)

After correcting historical source and receipt reads, all 12 previously seen follow-on responses matched their original answers and citations exactly on the live endpoint. The browser journey and the named personal-record regression also passed. [Post-fix verification](../eval/results/handbook_en/postfix_validation.json)

## Four résumé bullets and interview defenses

1. **Built a versioned English handbook index for 24 documents and verified authorization across lexical and vector retrieval, model inputs, and citation reads in 23 targeted checks.** If asked whether access could change mid-request, trace the stale Elasticsearch hit through PostgreSQL's current revision and generation checks. Reopen the same source after withdrawal. The 23 cases cover named scenarios and do not establish a production-wide incident rate.
2. **Benchmarked BM25, dense retrieval, and reciprocal rank fusion on 36 reserved employee tasks. Dense search reached 0.932 nDCG@10 on 31 evidence-bearing tasks at 51 ms p95 retrieval latency across the 36 queries.** If asked why fusion lost, show the travel booking lead-time question (dense rank 1, fusion rank 7) and the Navan account setup question (dense rank 8, fusion rank 2). On 300 SciFact queries fusion wins. The 51 ms measurement includes the encoder and canonical reread for the original ranking run. [Per-question ranks](../eval/results/handbook_en/test_rank.json)
3. **Diagnosed grounding failures with 108 local-model runs using retrieved, gold, and empty contexts, then shipped a source-line reader that completed 10 of 12 fresh employee tasks.** If asked why an exact quote is insufficient, show the first reader's invented denial: the passage describes a process and contains no claim status. The gold-context control completed 22/31 answerable tasks. The follow-on accounts-payable miss still had both required source lines in the request. [Rubric decisions](../eval/results/handbook_en/review_labels.json) · [Follow-on traces](../eval/results/handbook_en/followon_rank.json)

4. **Built a single-machine RAG evaluation harness and completed 453 of 453 employee question-and-receipt workflows at 0.5 offered requests per second, with per-run p95 latency of 1.55–1.61 s across three five-minute runs.** If asked what counts as completion, show the authenticated POST and receipt GET. A completed response may ask for clarification or decline a private-record request. Correctness is measured separately with labeled tasks. The highest tested rate establishes a measured operating point. [k6 summaries](../eval/results/handbook_en/load)

## Single-machine service measurements

k6 sent six recurring English questions through an authenticated employee session. Each original load cell ran for five minutes, repeated three times. The ranges below span the three separately measured percentiles. The host allocated six CPUs and about 17.6 GiB of memory to WSL and had an RTX 5070 Laptop GPU with 8 GiB of VRAM.

| Endpoint | Offered requests/s | Completed | Per-run p50 (ms) | Per-run p95 (ms) |
| --- | ---: | ---: | ---: | ---: |
| Search | 1 | 901 | 49–50 | 54–61 |
| Search | 2 | 1,802 | 48 | 54–55 |
| Search | 5 | 4,503 | 47–48 | 51–55 |
| Answer and receipt | 0.1 | 91 | 1,144–1,186 | 1,648–1,712 |
| Answer and receipt | 0.25 | 227 | 1,110–1,122 | 1,583–1,644 |
| Answer and receipt | 0.5 | 453 | 1,038–1,085 | 1,552–1,614 |

The 18 runs completed 7,206 searches and 771 question workflows with zero failed tasks or dropped iterations. These are measurements on a shared workstation with a fixed input mix and warmup before each phase. The service ran ascending loads, so cache state, run order and changing concurrency can affect comparisons between rates. Each low-rate round completed about 30 tasks.

After deploying the expiry correction, a further five-minute run at 0.5 offered questions/s completed 151/151 workflows at 1,057 ms p50 and 1,572 ms p95. It had zero failures and dropped iterations. The original 18 runs and this post-fix check are separate measurements. [Post-fix k6 run](../eval/results/handbook_en/postfix_load/answers-30pm-1.json) · [Recomputed summary](../eval/results/handbook_en/summary.json)

During the answer phase, 538 five-second samples found zero pending TCP accepts at the API, encoder and Ollama listeners. This sampler cannot observe waiting inside the model runner. Peak resident model VRAM was 4,924,207,104 bytes and peak device usage was 5,029 MiB. In a separate six-question diagnostic, median reader time was 978 ms and retrieval including neighboring sections took 90 ms. A single idle-unloaded versus resident-repeat comparison took 3,739 ms versus 717 ms in the reader. Disk caches remained warm. [Raw load runs](../eval/results/handbook_en/load) · [Resource samples](../eval/results/handbook_en/load_resources.jsonl) · [Phase timings](../eval/results/handbook_en/stages.json) · [Cold run](../eval/results/handbook_en/cold.json)

## Run on one machine

Use Linux or WSL, Python 3.11, uv, Docker Compose, and a local Ollama service on port 11434. The application, OIDC, PostgreSQL, Elasticsearch and CPU encoder use loopback ports 18865, 18866, 18867, 18869 and 18870. Start from the repository root. Store the downloaded weights and source outside the checkout.

```bash
export HANDBOOK_DATA=/tmp/rag-handbook-en
uv sync --frozen
.venv/bin/python -m scripts.handbook_data source "$HANDBOOK_DATA"
.venv/bin/python -m scripts.handbook_data weights "$HANDBOOK_DATA"
uv venv --python 3.11 "$HANDBOOK_DATA/encoder-env"
export ENCODER="$HANDBOOK_DATA/encoder-env/bin/python"
uv pip install --python "$ENCODER" --index-url https://download.pytorch.org/whl/cpu torch==2.8.0
uv pip install --python "$ENCODER" sentence-transformers==5.1.2 transformers==4.57.1 httpx
ollama pull qwen2.5:latest
.venv/bin/python -m scripts.handbook_pilot infra
```

Run `"$ENCODER" -m scripts.handbook_encoder` in a terminal with the same `HANDBOOK_DATA`. The encoder uses four CPU threads. Then initialize the isolated catalog and serve the employee API.

```bash
.venv/bin/python -m scripts.handbook_pilot seed
.venv/bin/python -m scripts.handbook_pilot exec -m app.policy.handbook_index
.venv/bin/python -m scripts.handbook_pilot serve
```

For the optional token-bounded catalog, run `"$ENCODER" -m scripts.handbook_layout "$HANDBOOK_DATA"`, set `HANDBOOK_LAYOUT=bounded`, then repeat the seed and heading-index commands. This creates a separate PostgreSQL database and Elasticsearch index on the same local services. Unset the variable to return to the measured catalog.

The seed checks the database address before setting the empty trial's vector dimension. The heading-aware index retains the old generation. To shut down, stop the API and encoder processes started above, then run `HANDBOOK_REALM="$HANDBOOK_DATA/realm.json" docker compose -f ops/policy/handbook.compose.yml stop`. This retains the trial data. The runtime manifest identifies the exact Ollama digest used during measurement. Check that digest before comparing numbers across machines. [Environment and input hashes](../eval/results/handbook_en/environment.json)

## Reproduce the evidence

- **First comparison.** On a fresh isolated catalog, run these commands after `seed` and before building the heading-aware index. Set `OUT` to an empty local output directory. To keep a previous trial, stop its services and set `COMPOSE_PROJECT_NAME=rag-handbook-replay` before starting the new trial on the same ports. Compose will create separate volumes. `HANDBOOK_BM25_MIN_MATCH=50% .venv/bin/python -m scripts.handbook_pilot eval ranking dev "$OUT/dev-original.json"` recovers the original match rule. Repeat without the environment override for the tuned baseline. Use `eval ranking test "$OUT/ranks.json"` and `eval answers test "$OUT/answers.json" --mode vector` for the reserved set. The empty-context control calls the same generator. Some unsupported outputs are suppressed by quote validation. Use `exec -m scripts.handbook_profile --lexical` to replay the two BM25 clauses and the English analyzer on the retained original index.
- **Serving reader.** After switching the index and starting the service, run `.venv/bin/python -m scripts.handbook_pilot exec -m scripts.handbook_acceptance`, `-m scripts.handbook_followon_eval` and `-m scripts.handbook_access --live`. These commands refresh their result files. Each citation is opened over HTTP and checked against its exact source substring. To repeat the browser journey run `python -m scripts.handbook_browser --chromium /path/to/chrome` from an environment with Playwright.
- **External benchmark.** Download the archive with `.venv/bin/python -m scripts.handbook_data scifact "$HANDBOOK_DATA"`. Install `ir_measures==0.4.1` using `uv pip install --python "$ENCODER" --target "$HANDBOOK_DATA/ir" ir_measures==0.4.1`. Run `PYTHONPATH="$HANDBOOK_DATA/ir:." "$ENCODER" -m scripts.handbook_public_eval scifact "$OUT/scifact.json"`. The test uses official BEIR relevance judgments and pytrec_eval-backed metrics. Use `"$ENCODER" -m scripts.handbook_public_eval chunking "$OUT/chunks.json"` for the separate development-only chunking comparison. [BEIR](https://github.com/beir-cellar/beir)
- **Service measurements.** Set `K6` to the k6 binary and run `.venv/bin/python -m scripts.handbook_pilot exec -m scripts.handbook_load --out "$OUT/load"`. The driver authenticates a fresh employee per cell, measures search and full answers separately, and includes receipt reads in answer latency. It warms up before each phase, increases rates in order, runs each rate three times for five minutes and stops increasing load after failed or dropped work. The API holds the authorization transaction during model inference, returns a receipt after inference, and serves the completed result on GET. The timings include both calls. Use a new output directory each run. For the post-fix check, add `--phase answers --per-minute 30 --rounds 1 --seconds 300`. To collect Linux accept-queue and residency samples alongside the driver, run `.venv/bin/python -m scripts.handbook_load_observer --driver-pid <pid> --load-dir "$OUT/load" --output "$OUT/resources.jsonl"`. `scripts.handbook_profile` reports native encoder, vector-store, lexical and generation timings. `scripts.handbook_cold` measures first model load only after natural idle expiry. [Individual load runs](../eval/results/handbook_en/load) · [Phase timings](../eval/results/handbook_en/stages.json)
- **Recalculate the report.** `.venv/bin/python -m scripts.handbook_results` recomputes employee retrieval metrics from original rankings, the paired interval and the load summaries. `scripts.handbook_review mask` produces arm-masked answer cards, and `scripts.handbook_review score` applies the saved judgments. See the CLIs' `--help` for file arguments. The full repository suite passed 427 tests using a separate PostgreSQL test database and the legacy IK-enabled test Elasticsearch instance. Point `TEST_DATABASE_URL` and `ELASTICSEARCH_URL` at disposable test services before running `.venv/bin/python -m pytest -q`. [Full test output](../eval/results/handbook_en/pytest.txt)

All handbook quotations are from [GitLab's pinned source](https://gitlab.com/gitlab-com/content-sites/handbook/-/tree/9b5844e6d135c9dbea3dbef15b6d73aefbd26018/content/handbook). The [upstream license notice](../app/policy/hotel_source.LICENSE) matches that revision. Public weights come from [BAAI](https://huggingface.co/BAAI/bge-small-en-v1.5) and run through [Sentence Transformers](https://www.sbert.net/). The measurements establish local behavior and capacity. Employee time saved, adoption and production-scale impact require independent usage data.

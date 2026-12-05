# Policy refactor experiments

[Measured results](RESULTS.md) · [Five engineering changes and interview questions](INTERVIEW.md) · [Connection pool and browser verification](pool/README.md)

## Restore the measured source

The incremental [source bundle](source.bundle) contains four local commits rooted at baseline 3c4b228. The phase1 ref freezes the initial acceptance candidate. The formal-load ref contains the exact application and k6 code used for the eighteen formal measurements. The formal-load-resumed ref changes only the measurement driver to preserve overloaded runs and check final drain. The candidate ref contains the pre-pool implementation and retrieval tools. The final API and browser snapshots are in the [pool archive](pool/README.md#源码与测量版本). Source digests and the machine configuration are listed in [environment.json](environment.json). The benchmark-specific 64-user realm is generated from the checked-in synthetic realm by the dispatch driver.

Run from a copy of the baseline repository to inspect any snapshot. These commands operate locally.

    git bundle verify eval/results/policy_refactor/source.bundle
    git fetch ./eval/results/policy_refactor/source.bundle 'refs/heads/*:refs/policy-experiments/*'
    git show refs/policy-experiments/formal-load:scripts/bench/policy_arrivals.js

## Reproduce the employee workflow

Use an isolated Linux/WSL checkout with Docker Compose, Python 3.11 and uv. Start with a fresh pilot volume, so published dates and role changes from a previous experiment do not enter the comparison. Run the reference commit `3c4b228708f350ef934dcd29e70fe452c0563d4d` and candidate sequentially in separate Compose projects and state directories. They share loopback ports 18765–18769. The archived business dates were 2026-12-31 and 2027-01-01. Set the candidate boundary on a fresh seed as shown below. The original release computes the boundary from the seed month. To repeat the original release comparison in another month, restore its archived-equivalent logical seed or use its frozen API report. The comparison checks case IDs, roles, dates and fixture hashes.

```bash
export POLICY_COMPOSE_PROJECT=rag-policy-candidate
export POLICY_SEED_BOUNDARY=2027-01-01
export POLICY_STATE_DIR="$(mktemp -d)"
python3 scripts/policy_pilot.py up
POLICY_BASELINE_REPORT=/absolute/path/to/baseline/paired.json python3 scripts/policy_pilot.py verify
python3 scripts/policy_pilot.py stop
```

The archived baseline and phase-one candidate directories contain public API case results, drill names and the twelve-request load probe. Only the candidate rows from each release go into the cross-release comparison. The inline one-pass ablation in each report measures the effect of disabling reference resolution. Internal queue times from the inline ablation do not represent employee latency. Numeric seed values and spans are checked after mapping each fresh database's revision IDs to their logical policy identifiers.

## Reproduce the Chinese retrieval experiment

Start the isolated pilot. Use one separate CPU-only Python environment for the encoder. The commands pin PyTorch, Sentence Transformers, Transformers, the BGE model revision and the public data revision. Keep data and weights outside the checkout.

```bash
BENCH_DIR="$(mktemp -d)"
uv venv --python 3.11 "$BENCH_DIR/venv"
uv pip install --python "$BENCH_DIR/venv/bin/python" --index-url https://download.pytorch.org/whl/cpu torch==2.8.0
uv pip install --python "$BENCH_DIR/venv/bin/python" sentence-transformers==5.1.2 transformers==4.57.1
"$BENCH_DIR/venv/bin/python" scripts/prepare_retrieval_benchmark.py "$BENCH_DIR"
uv run --inexact --extra dev --extra parsers --with numpy==2.4.6 python -m scripts.policy_retrieval_benchmark "$BENCH_DIR" "$BENCH_DIR/public-results.json"
.venv/bin/python -c 'import sys; from scripts.policy_pilot import run; run("-m","scripts.policy_retrieval_fixture",sys.argv[1])' "$BENCH_DIR/policy-fixture.json"
"$BENCH_DIR/venv/bin/python" scripts/prepare_retrieval_benchmark.py "$BENCH_DIR/policy" --policy-fixture "$BENCH_DIR/policy-fixture.json" --model-dir "$BENCH_DIR/model"
uv run --inexact --extra dev --extra parsers --with numpy==2.4.6 python -m scripts.policy_retrieval_benchmark "$BENCH_DIR/policy" "$BENCH_DIR/policy-results.json"
```

The external experiment takes 100 questions from LeCoQA's published test split by stable hash. Every labeled article is in the pool; other articles are selected by stable hash to reach 10,000. Ranking uses questions, names and bodies. Gold identifiers only select the evaluation pool and score outputs. Results report macro Recall@5 against the published evidence IDs. Paired bootstrap intervals resample by the first labeled statute. The pool is smaller than the source corpus, and the public benchmark measures cross-domain clause retrieval. It provides no evidence of employee authorization or private policy accuracy. [LeCoQA dataset and source](https://github.com/oneal2000/LeCoQA/tree/538b29936f988ee063fb789ad5d3aef3bf217932) · [BGE model card](https://huggingface.co/BAAI/bge-small-zh-v1.5/tree/7999e1d3359715c523056ef9478215996d62a620)

The business replay covers 13 original questions and nine seeded sections. Six questions have labeled first-hop evidence; the other seven remain in the behavior suite for clarification and abstention. Each ranker sees the same eligible IDs. Both studies use the repository's Chinese BM25 analyzer and RRF implementation and a session-local 512-dimensional pgvector table with exact cosine search. The encoder, database lookup and fusion timings are separate. The storage counters refer to bytes on disk.

## Independently sourced employee questions

The [32-row label index](employee_labels.jsonl) lists the source item, independently cited article, and SHA-256 of the exact question used for ranking. Its Chinese topic labels are reader aids.

The Jining HR bureau's 2021 compensation handbook and two Suzhou 12333 hotline issues predate this implementation. Questions are extracted into a local fixture from the original files. Publishers supply article citations. The query sent to each ranker contains only the published question. The checked-in results contain source IDs and returned article IDs. To inspect a row's wording, rebuild the local fixture and use its question ID. The corpus contains every article present in the pinned corpus for the seven cited instruments (264 articles). These examples test retrieval of the article the publisher cited. Some other articles contain similar language.

Selection was frozen before ranking the employee set. Of the handbook's 68 numbered questions, 20 have exactly one named document and one explicit article mention in the grounds field that uniquely resolves in this corpus. Seven of eight questions from Suzhou issue 33 and five of seven from issue 42 meet the citation rule. Issue 42 question 2 names article 8 of the ordinance for a rule contained in the implementing measures. This inconsistent label is excluded; the other exclusions lack explicit article citations. Labels cover public HR policy on pay, leave and benefits. Employer-specific permissions, versions and cross-library exception resolution are scored by the separate employee API suite. [Jining HR bureau handbook](https://hrss.jining.gov.cn/attach/0/01d72ac83d084fcaa5d5984125a834b3.pdf) · [Suzhou issue 33](https://hrss.suzhou.gov.cn/jsszhrss/zcwd/202402/14fb1cd8901c49e499f09384dd024569.shtml) · [Suzhou issue 42](https://hrss.suzhou.gov.cn/jsszhrss/zcwd/202501/b169da4494f9493586e25f73d402424c.shtml)

Use the fixed public-study settings without development on the 32 employee questions. The primary measure is macro Recall@5. Record top-1 hits and per-question changes to expose ambiguity. Treat the seven-family bootstrap as descriptive. A change of the employee service requires a consistent benefit on relevant employee cases with acceptable measured latency. Raw counts take priority when samples are small.

```bash
.venv/bin/python -m scripts.prepare_employee_evidence "$BENCH_DIR/hr_sources" "$BENCH_DIR/data/corpus.jsonl" "$BENCH_DIR/hr-fixture.json"
"$BENCH_DIR/venv/bin/python" scripts/prepare_retrieval_benchmark.py "$BENCH_DIR/employee" --fixture "$BENCH_DIR/hr-fixture.json" --model-dir "$BENCH_DIR/model"
uv run --inexact --extra dev --extra parsers --with numpy==2.4.6 python -m scripts.policy_retrieval_benchmark "$BENCH_DIR/employee" "$BENCH_DIR/employee-results.json"
```

## Reproduce the dispatch experiment

**Shared setup.** From the source checkout with its project environment installed, set `COPY` to the absolute path of a fresh disposable checkout of the version under test, `K6` to the k6 v2.4.0 executable, and `OUT` to a fresh results directory. Use a new Compose project and local ports 18765–18770. Generate the 64-user realm before the first startup.

```bash
.venv/bin/python -m scripts.policy_dispatch_benchmark realm "$COPY/ops/policy/realm.json"
cd "$COPY"
export POLICY_STATE_DIR="$(mktemp -d)"
export POLICY_COMPOSE_PROJECT="rag-load-$(date +%s)"
export POLICY_SEED_BOUNDARY=2027-01-01 K6_TIMING_MODE=wall
mkdir -p "$OUT"
python3 scripts/policy_pilot.py up
```

For the six final 10/s legs, continue with the [pooled-service commands](pool/README.md#独立复跑五分钟试验). For the preceding eighteen-leg experiment at 2, 5 and 10 questions/s, use the short-connection snapshot and run:

```bash
.venv/bin/python -c 'from scripts.policy_pilot import run; import sys; run("-m","scripts.policy_dispatch_benchmark","run",sys.argv[1],sys.argv[2],"--seconds","300","--rates","2","5","10","--repeats","3")' "$K6" "$OUT"
python3 scripts/policy_pilot.py stop
```

The driver warms both APIs with three questions each. They share one worker, database and broker. Port 18765 uses fast dispatch and 18770 uses periodic dispatch. The fixture admits at most four outstanding jobs per owner and 200 globally. It alternates A/B order, mixes four questions and polls at 500 ms. The historical comparisons use the wall clock for client timing and PostgreSQL timestamps for server timing. The separate [elapsed-clock check](timer_check/load.json) uses k6’s elapsed timer.

The original driver stopped after the first saturated periodic leg. Its cutoff report and task IDs were recovered. The resumed driver repeated login and warmup and verified the final drain. The published run times exclude the interruption. Use the current checkout’s `python3 scripts/summarize_policy_dispatch.py RESULTS_DIR SUMMARY_JSON` to check stored IDs and reconstruct per-run percentiles. [Original overload record](dispatch/overload_diagnosis.json)

## Reproduce delivery failures and repository tests

The [acceptance commands](pool/README.md#单独验收问答权限与浏览器) exercise browser recovery, stop Redis, interrupt a worker and run pytest against the isolated database and search index.

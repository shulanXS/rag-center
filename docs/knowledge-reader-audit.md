# Why 38 retrieved facts produced 20 complete answers

The historical single-pass arm answered 20 of 32 questions. The 38 labels are occurrences of required evidence across questions. A cross-document question can require two, and an absent-record question contributes zero. The 20 candidates are chunks. The reader considers the first eight, packs individual source spans into 2,000 evidence tokens, and returns item-level conclusions with citations. A question passes only when the complete answer, attached evidence, and disposition agree with the rubric.

| Old ID | Required / in prompt / cited | What failed |
|---|---:|---|
| 02 | 1 / 0 / 0 | The ten-business-day notice was in candidate 9. Only eight candidates were eligible for packing. |
| 04 | 1 / 1 / 1 | Correctly excluded unresolved disputed charges. Added an unasked resolution timeline, turning a complete answer into a partial. |
| 08 | 1 / 0 / 0 | The training-before-processing rule was in candidate 5. Its line did not fit the first evidence pack. |
| 14 | 2 / 1 / 1 | The Georgia centrally billed exemption at rank 1 survived. The notice period at rank 7 did not fit the pack. The answer omitted the notice. |
| 16 | 2 / 2 / 2 | Correctly identified the Georgia waiver. For day 46 it added suspension to the payment request. The cited table row establishes only the request. |
| 17 | 1 / 1 / 1 | Called the account current through day 45, then declared the same status missing. |
| 20 | 1 / 1 / 0 | The day-61 row permitted suspension unless the A/OPC directed otherwise. The reader declined the question. |
| 23 | 2 / 2 / 1 | Supported the merchant’s right to ask. Omitted that Florida does not require the certificate for the federal employee. |
| 24 | 2 / 2 / 1 | Cited the centrally billed waiver without the separately labeled fee amount and declared an unrequested sales-tax item missing. |
| 30 | 0 / 0 / 0 | Correct overall refusal, but the gap was “Tickets” instead of the transaction ID on the rental receipt. |
| 31 | 0 / 0 / 0 | Named a Florida certificate heading instead of the unknown signer of the employee’s last form. |
| 32 | 0 / 0 / 0 | Named a Zendesk view instead of the unknown identity of the assigned card analyst. |

Every required occurrence was present in the top 20. Source-span packing retained 35 of 38. Final citations matched 30 of 38 labeled anchors. Matching anchors measure provenance. They do not certify what an answer asserts, as question 16 demonstrates. The first observed failure for three questions was packing, six had complete evidence and failed during answer generation, and three required a correctly scoped refusal. No failure here first appeared in the top-20 retrieval stage. In 08 and 14 the relevant line had already been skipped before the final model-window check.

The first candidate changed the prompt and put evidence IDs before the conclusion in the output schema. On the first fresh cohort it returned insufficient evidence for every question. It passed the four absent-record cases, compared with the historical reader’s 16/32 overall. Both versions received the same 29 of 36 exact anchors in the prompt and made 32 model calls apiece. The historical reader cited 24 labeled anchors and this proposal cited zero. The run does not isolate prompt wording from field order. This candidate was rejected. [Frozen candidate](../eval/results/knowledge/reader-audit/rejected-reader.py.txt) · [First paired scorecard](../eval/results/knowledge/reader-audit/fresh/summary.json)

The revised candidate keeps the historical prompt and field order. For a standalone English yes/no question with no listed conjunction, secondary interrogative or clause boundary, the JSON schema permits a single decision. That single decision can cite multiple sources. Other questions retain the eight-item ceiling. Fully missing answers with an invented topic or a single topic use the employee’s exact request or explicit clauses as their display topic. The original model topics remain available for the optional documentary lookup before response assembly. Partial answers and clarifications keep their distinct semantics.

Replaying the twelve old misses during development recovered four whole questions (04, 30, 31 and 32). In 24, removing the unrelated gap fixed the status, but the answer still did not cite the source of the $5 amount. Question 16 still overstated the day-46 rule. These old cases informed the changes and do not count toward fresh validation. [Replayed answers for all 12](../eval/results/knowledge/reader-audit/old-failure-replay.json)

[Historical answers and coverage](../eval/results/knowledge/cross/holdout.jsonl) · [Historical blind adjudication](../eval/results/knowledge/cross/summary.json) · [Old-corpus rank and pack replay](../eval/results/knowledge/reader-audit/old-ranks.json)

## First fresh evaluation

The lab added four source snapshots from two new families to the 23-document backdrop. The two engineering documents are PEP 387 and PEP 602. The two editorial documents are NIST’s 2023 SI prefix update and the first two native PDF pages of its January 2021 writing guide, including Table 1. The PDF page extract has its own hash and preserves original page numbers. The manifest pins both original and materialized hashes. These are public reference tasks for a simulated employee population. The new corpus has 27 documents and 386 chunks.

The 32 fresh questions include eight single-document lookups, eight two-document questions, eight table or conditional decisions, four partially answerable questions and four unavailable records. An editorial employee cannot read the Python sources. One partial question explicitly exercises that boundary. Both versions use the frozen dense retriever, qwen2.5 model digest, temperature 0, seed 31 and single-pass limits. The runner alternates execution order and compares ordered evidence IDs before scoring. A shuffled deck masks arm labels and deduplicates identical cards. An implementing AI scored the meaning of each item against its own quotations. The exact-anchor counts are kept separately.

[Questions and fact anchors](../eval/fixtures/reader_holdout/questions.json) · [Preregistered decision and rubric](../eval/fixtures/reader_holdout/protocol.json) · [Source manifest](../eval/fixtures/reader_holdout/sources.json) · [Frozen input hashes](../eval/results/knowledge/reader-audit/registration.json)

## Independent confirmation and reproduction

| Second cohort | Historical reader | Revised reader |
|---|---:|---:|
| Single-document lookup | 5/8 | 5/8 |
| Two-document question | 2/8 | 2/8 |
| Table or conditional decision | 4/8 | 5/8 |
| Partially answerable | 2/4 | 2/4 |
| Unavailable record | 2/4 | 4/4 |
| **Complete question** | **15/32** | **18/32** |
| Labeled evidence in top 20 / in prompt / in final citations | 32 / 27 / 23 of 36 | 32 / 27 / 23 of 36 |
| Inference calls | 32 | 32 |

The local default passed its preregistered gate. In 17, the init-container ordering was already correct but the old reader also declared it missing. The revised response delivered one cited decision. In 30 and 31, the unknown approver of the latest bulletin and the live pod restart count replaced irrelevant headings. No previously passing case regressed. All 32 paired rankings and ordered input packs matched. The gain is 9.375 percentage points on this cohort. There were only three discordant pairs (exact two-sided paired sign test p = 0.25). It does not establish a population-level effect.

Of the six remaining two-document failures, five were missing at least one exact labeled anchor in the prompt. In three of those five, both anchors were in the top 20. The remaining two already lacked one anchor in the top 20. The sixth received both anchors but added an unsupported item-level assertion. Cross-document coverage and claim support remain open. The original day-46 error also remains reproducible. The diagnostic to try next is a coverage-aware selection of complete source spans within the same evidence budget, evaluated against ordinary single-fact requests as well as multi-document questions.

[Paired second scorecard](../eval/results/knowledge/reader-audit/confirmation/summary.json) · [Blind grades](../eval/results/knowledge/reader-audit/confirmation/grades.json) · [Answers and exact evidence IDs](../eval/results/knowledge/reader-audit/confirmation/replay.jsonl) · [Gate and verification](../eval/results/knowledge/reader-audit/decision.json) · [Authenticated portal and saved receipts](../eval/results/knowledge/reader-audit/portal-smoke.json)

The second cohort uses the same five question strata and scoring rule with four new source snapshots. Two operational sources cover Kubernetes probes and init containers. The editorial sources cover accessible writing and plain language. One source is a native one-page PDF. The original 23 distractors and grants are the same as in the first experiment. None of the four PEP or NIST snapshots is in this generation. Each table of scores uses a within-cohort baseline.

The Kubernetes Markdown excerpts were normalized from documentation © The Kubernetes Authors, distributed under CC BY 4.0. The WAI excerpt was normalized from *Writing for Web Accessibility*, edited by Kevin White, Shadi Abou-Zahra and Shawn Lawton Henry, © World Wide Web Consortium. The NARA PDF and the government NIST material are pinned at their source URLs. The PEP excerpts are from PEP 387 and PEP 602; each original page contains its authorship and licensing information. [Kubernetes probe guide](https://kubernetes.io/docs/concepts/workloads/pods/probes/) · [Init containers](https://kubernetes.io/docs/concepts/workloads/pods/init-containers/) · [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) · [WAI writing tips](https://www.w3.org/WAI/tips/writing/) · [W3C license](https://www.w3.org/copyright/software-license/) · [NARA PDF](https://www.archives.gov/files/open/plain-writing/plain-language-top-ten.pdf) · [Source hashes](../eval/fixtures/reader_confirmation/sources.json)

Start the local encoder, pinned Ollama reader, PostgreSQL and Elasticsearch as in the [mixed-format setup](knowledge-cross.md). From the repository root, choose a separate empty database in DATABASE_URL, a fresh Elasticsearch index in KNOWLEDGE_INDEX and a new KNOWLEDGE_DATA directory. Copy reader-tokenizer.json from the prepared original data directory. MODEL_DIR points to the same local BGE model. This example uses the confirmation cohort.

```bash
python -m scripts.knowledge_sources "$KNOWLEDGE_DATA" --tokenizer "$MODEL_DIR/tokenizer.json" \
  --additional-sources ops/knowledge/finance/sources.json \
  --additional-sources eval/fixtures/reader_confirmation/sources.json
python -m app.knowledge.index init
python -m app.knowledge.index import
EMP=34000000-0000-4000-8000-000000000001
HR=34000000-0000-4000-8000-000000000002
for actor in "$EMP" "$HR"; do
  for library in editorial finance; do
    python -m app.knowledge.index grant "$actor" "$library"
  done
done
python -m app.knowledge.index restrict finance gsa/card "$HR"
OUT=/tmp/rag-confirmation-replay
python -m scripts.knowledge_reader_eval run --cohort confirmation --out "$OUT"
python -m scripts.knowledge_reader_eval blind --cohort confirmation --out "$OUT"
```

Grade cards.json before opening key.json. Save one object per card ID in grades.json with a boolean pass and a reason. The runner refuses to overwrite previous output. Then run `python -m scripts.knowledge_reader_eval summarize --cohort confirmation --out "$OUT"`. To replay the rejected experiment use its own empty database and index, substitute reader_holdout/sources.json, pass `--cohort first` and, for the run step, `--candidate-file eval/results/knowledge/reader-audit/rejected-reader.py.txt`. To trace the old twelve, point back at the original 23-document database and run `python -m scripts.knowledge_reader_diagnose --with-answers --out /tmp/old-misses.json`.

[Second cohort and reference facts](../eval/fixtures/reader_confirmation/questions.json) · [Second scoring protocol](../eval/fixtures/reader_confirmation/protocol.json) · [Registration](../eval/results/knowledge/reader-audit/confirmation-registration.json)

## Frozen single-pass evidence trace

The [confirmation baseline](../eval/results/knowledge/reader-audit/single-pass-baseline) records one real dense search and one local Ollama call for each of the 32 known regression questions. The collector observes the ranked chunks returned inside the employee reader and the numbered evidence transmitted in its HTTP request. Every item citation must resolve to the same quote and source location in that request. Access and active revision are checked when collecting each trace. The fixture contains public source material and simulated employee identities.

From the repository root, use the project environment to verify the capture or inspect an individual question offline:

```bash
BASELINE=eval/results/knowledge/reader-audit/single-pass-baseline
.venv/bin/python -m scripts.knowledge_single_pass verify --out "$BASELINE"
.venv/bin/python -m scripts.knowledge_single_pass show --out "$BASELINE" --case confirm-11
```

The case view includes all ranked candidates, ordered model inputs with Markdown lines or PDF regions, per-item conclusions and citations. In `confirm-11` the top 20 contain both the Service endpoint and init-container probe facts. Only the endpoint fact reaches the model. The coverage counts in `verification.json` count labeled fact occurrences. Whole-answer correctness requires a separate semantic review.

To capture again, prepare the confirmation database, tokenizer and local model services using the preceding reproduction instructions. Set `DATABASE_URL` and `KNOWLEDGE_DATA` to that fixture and choose a **new** output path:

```bash
.venv/bin/python -m scripts.knowledge_single_pass capture --out /tmp/knowledge-single-pass-replay-01
```

The frozen generation contains 27 documents and 371 chunks. Capture checks the registered model digest, reader, tokenizer and fixture files, then compares every ordered candidate list and input span list with the archived confirmation run. The manifest records the model settings, evidence budget, permitted document revisions, software hashes and host information. `baseline.zip` preserves the executed reader, retriever, harness, dependency lock and confirmation inputs for use in a separate checkout after the code changes. A completed capture has a `verification.json` file and passes the offline verifier. If a run is interrupted, use a fresh directory for the retry.

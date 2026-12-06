# Why 38 retrieved facts produced 20 complete answers

> 历史实验记录。当前 DeepSeek 配置、实测质量和延迟请看 [README](../README.md#reader-acceptance)。本页历史得分不能作为当前阅读器的成绩。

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

The first candidate changed the prompt and put evidence IDs before the conclusion in the output schema. On the first fresh cohort it returned insufficient evidence for every question. It passed the four absent-record cases, compared with the historical reader’s 16/32 overall. Both versions received the same 29 of 36 exact anchors in the prompt and made 32 model calls apiece. The historical reader cited 24 labeled anchors and this proposal cited zero. The run does not isolate prompt wording from field order. This candidate was rejected. retired code snapshot · [First paired scorecard](../eval/results/knowledge/reader-audit/fresh/summary.json)

The revised candidate keeps the historical prompt and field order. For a standalone English yes/no question with no listed conjunction, secondary interrogative or clause boundary, the JSON schema permits a single decision. That single decision can cite multiple sources. Other questions retain the eight-item ceiling. Fully missing answers with an invented topic or a single topic use the employee’s exact request or explicit clauses as their display topic. The original model topics remain available for the optional documentary lookup before response assembly. Partial answers and clarifications keep their distinct semantics.

Replaying the twelve old misses during development recovered four whole questions (04, 30, 31 and 32). In 24, removing the unrelated gap fixed the status, but the answer still did not cite the source of the $5 amount. Question 16 still overstated the day-46 rule. These old cases informed the changes and do not count toward fresh validation. [Replayed answers for all 12](../eval/results/knowledge/reader-audit/old-failure-replay.json)

[Historical answers and coverage](../eval/results/knowledge/cross/holdout.jsonl) · [Historical blind adjudication](../eval/results/knowledge/cross/summary.json) · [Old-corpus rank and pack replay](../eval/results/knowledge/reader-audit/old-ranks.json)

## First fresh evaluation

The lab added four source snapshots from two new families to the 23-document backdrop. The two engineering documents are PEP 387 and PEP 602. The two editorial documents are NIST’s 2023 SI prefix update and the first two native PDF pages of its January 2021 writing guide, including Table 1. The PDF page extract has its own hash and preserves original page numbers. The manifest pins both original and materialized hashes. These are public reference tasks for a simulated employee population. The new corpus has 27 documents and 386 chunks.

The 32 fresh questions include eight single-document lookups, eight two-document questions, eight table or conditional decisions, four partially answerable questions and four unavailable records. An editorial employee cannot read the Python sources. One partial question explicitly exercises that boundary. Both versions use the frozen dense retriever, historical reader model digest, temperature 0, seed 31 and single-pass limits. The runner alternates execution order and compares ordered evidence IDs before scoring. A shuffled deck masks arm labels and deduplicates identical cards. An implementing AI scored the meaning of each item against its own quotations. The exact-anchor counts are kept separately.

[Questions and fact anchors](../eval/fixtures/reader_holdout/questions.json) · [Preregistered decision and rubric](../eval/fixtures/reader_holdout/protocol.json) · [Source manifest](../eval/fixtures/reader_holdout/sources.json) · [Frozen input hashes](../eval/results/knowledge/reader-audit/registration.json)

## Inspect a current trace

With the live demo running, use a fresh output directory. The verifier checks that the submitted text matches the authorized source spans and that each item cites its own evidence.

```bash
OUT="$(mktemp -d)/trace"
.venv/bin/python -m scripts.knowledge_pilot exec -m scripts.knowledge_single_pass capture --out "$OUT"
.venv/bin/python -m scripts.knowledge_single_pass verify --out "$OUT"
.venv/bin/python -m scripts.knowledge_single_pass show --case confirm-11 --out "$OUT"
```

# English employee hotel pilot

An employee asks about a conference room block before booking. The service reads the applicable published English policy, answers with a next step and links the source sections. If the answer depends on a missing fact, the employee can reply or correct an earlier quote.

## Run in Linux or WSL

Use Python 3.11, uv and Docker Compose with support for `up --wait`. Run the commands from the repository root. The `rag-hotel-english` project uses the same loopback ports (18765–18769) as the older demo. Run one pilot at a time. Keep the startup environment, including an optional `POLICY_STATE_DIR`, consistent when stopping it.

```sh
uv sync --locked --extra dev --extra parsers
.venv/bin/python -m scripts.hotel_pilot up
.venv/bin/python -m scripts.hotel_pilot verify
.venv/bin/python -m pytest -q tests/test_hotel_policy.py
```

Open [the employee portal](http://127.0.0.1:18765) and sign in with the synthetic employee account `employee` / `demo-employee-only`. Ask “The conference rate is cheaper than Navan. Can I book directly?” Then reply “$320” to the question about the USD nightly price including tax. The employee should see the AP exception step, payment method, reimbursement route and citations. “Start a new question” clears the thread for an unrelated request. To stop the project and keep its local volumes, run `.venv/bin/python -m scripts.hotel_pilot stop`.

## Source and decision

The five passages in [the source fixture](../app/policy/hotel_source.json) come from GitLab’s [Global Travel and Expense Policy](https://gitlab.com/gitlab-com/content-sites/handbook/-/blob/9b5844e6d135c9dbea3dbef15b6d73aefbd26018/content/handbook/finance/expenses.md). The fixture records line numbers and the full source file hash. [Upstream license](../app/policy/hotel_source.LICENSE). December 2, 2026 is the demo activation date chosen for this snapshot. GitLab’s publication date alone does not establish a legal or employment effective date.

- A conference room block cheaper than Navan is a listed exception. Above USD 300 per night, the handbook directs the employee to Accounts Payable for an exception. It also describes payment with a personal credit card and reimbursement in Navan Expense.
- Exactly USD 300 does not trigger the *above USD 300* rule. Outside bookings have a separate manager and AP Admin rule. The text does not expressly waive all approvals for a cheaper block.
- The employee supplies both the conference rate and any comparison with Navan. This service does not query live inventory, approve expenses, exchange currencies or file claims.
- If a revision is missing, ambiguous or withdrawn, the employee cannot obtain guidance from that revision. Reopening the answer and opening a source recheck the current employee’s access.

## Implementation

The opt-in English app reuses OIDC, PostgreSQL authorization, publication, receipts and citation spans. An indexed policy code selects the scoped clauses. A small English parser binds amounts to their quoted supplier, pricing basis and currency. It leaves unrecognized facts unset and asks for them when they would change the action. Bare amounts are accepted in direct reply to a request for a tax-inclusive nightly USD price. Decisions use the threshold on the reviewed revision. Both numeric clauses must agree. A material change to the payment or approval wording makes the decision unavailable until the action mapping is reviewed. No paid model or GPU is needed for this implementation.

The bounded PostgreSQL lookup and decision complete in the same transaction as the receipt. A `POST /api/questions` returns a 202 receipt; `GET /api/questions/{id}` returns the result. A continuation sends `previous_question_id` and the new English text. Ownership and evidence validation precede reuse of prior facts. The answer and its source dependencies commit together. Elasticsearch is used by the existing publication process; the English profile uses an English index and the employee question path uses PostgreSQL directly.

## What changed in the employee path

| Existing project decision | English pilot decision | Engineering trade-off |
| --- | --- | --- |
| Chinese policy suggestions, date vocabulary and an IK analyzer for employee retrieval | Use reviewed English clauses and typed quote extraction. The publication index uses the standard English analyzer. | Reject ambiguous facts. A general conversational assistant can understand a wider range of requests. |
| Schedule general retrieval and generation work for a short, bounded decision | Resolve the policy, bind the evidence and commit the receipt in one PostgreSQL transaction behind FastAPI. | Avoid a worker hop here. A slow model or a large document-processing job would warrant a queue. |
| Treat an answer with plausible citations as sufficient | Verify the decision, the source revision, the exact span and the right to read it. Test an incorrect approval, swapped quotes and a withdrawn revision. | Source support and arithmetic correctness fail independently. |
| Existing employee identity and policy catalog | Retain Keycloak OIDC, receipt ownership, publication and withdrawal. | These controls protect an employee revisiting an old decision. In a one-policy pilot, building an identity service or an expense system would add no booking value. |

## Release and load checks

The [case manifest](../eval/fixtures/hotel_cases_en.json) contains 12 author-written situations with three wordings each. The split groups by situation. Its labels and the source fixture are versioned. This is a single-author regression set; it does not estimate company-wide accuracy. The structured table gets labeled facts. The employee endpoint and Onyx each receive the original English text. Report the three measurements separately.

`verify` signs in through Keycloak, checks every expected action and cited section, follows clarifications and corrections and verifies receipt ownership. A rollback-only withdrawal exercise checks the answer, source, continuation and a fresh request. For each of the 12 incomplete-rate questions both systems get the same follow-up specifying USD 320 per night including tax and a cheaper conference block. Three corrupt outputs exercise the grader. The report defaults to `eval/reports/hotel/quality.json`.

With the local app running and a k6 binary on PATH, run the following from a quiet machine. Specify `--k6 /path/to/k6` if needed.

```sh
.venv/bin/python -m scripts.hotel_load eval/reports/hotel/load-01
```

The [k6 constant-arrival-rate executor](https://grafana.com/docs/k6/latest/using-k6/scenarios/executors/constant-arrival-rate/) offers 1, 2 and 5 employee tasks per second for three five-minute runs per rate. One third need a clarification. The client immediately supplies the fixed reply. Final latency includes both HTTP turns and excludes human think time. Because the employee decision commits inline, the measured submission already includes the database decision and receipt write. The local application and database are warm. k6 records accepted request time, time to first guidance, time to final guidance, dropped iterations, errors, rejections and completions. Successful response checks require the expected business action. Each load run uses a newly authenticated local employee session. Raw sessions are not written to the report.

## Employee quote corrections

The employee can withdraw a Navan quote, correct a price stated before tax or in another currency, or retract a comparison. For example, after a USD 280 block and a USD 350 Navan quote, “Navan’s quote expired” removes the Navan price and its source. The block price stays available. The next question asks whether the block is cheaper for the same stay. A replacement Navan price of USD 270 routes the employee to the manager and AP Admin for an outside booking.

The [quote correction cases](../eval/fixtures/hotel_quote_updates_en.json) were labeled before changing the parser. All ten conversations ran through the same authenticated employee API, source checks and grader on each version. The previous version passed 2/10 complete conversations and 13/24 turns. The updated version passed 10/10 conversations and 24/24 turns. The original 36 first questions and 12 rate follow-ups also passed. These counts describe synthetic regression data. [Before-and-after records](../eval/results/hotel_en/quote-updates.json)

Run `python -m scripts.hotel_pilot verify` to replay both suites. The correction workload uses the same case fixture and checks the expected facts at each HTTP turn. Across three runs at five conversations per second on the same WSL2 host, all 903 conversations completed with 2,163 accepted turns. End-to-end p95 ranged from 58 to 61 ms. Failures, timeouts, rejections and dropped iterations were all zero. [Run summaries](../eval/results/hotel_en/quote-updates-load/summary.json) With k6 on PATH, reproduce its three one-minute runs using the command below. The 45-minute booking workload and Onyx comparison elsewhere in this guide describe the original evaluation.

```sh
.venv/bin/python -m scripts.hotel_load eval/reports/hotel/quote-updates-load-01 --workload quote-updates --rates 5 --seconds 60 --repeats 3
```

## Open-source comparison

Use the [Onyx CE Standard deployment](https://docs.onyx.app/deployment/local/docker), tagged v5.2.2. The comparison uses its public ingestion and chat APIs. Index the same five hotel clauses in an empty local evaluation instance, configure access to the local Ollama model and use a fresh chat per question. Only internal search is available to those chats. Server, model, prompts and corpus affect results.

The comparison client targets the local API on port 18771. Set `HOTEL_ONYX_EMAIL` and `HOTEL_ONYX_PASSWORD` for an administrator in that disposable instance, then run:

```sh
.venv/bin/python -m scripts.hotel_onyx prepare
.venv/bin/python -m scripts.hotel_onyx compare --output eval/reports/hotel/onyx.json
```

The client creates a named ingestion connector using the [upstream integration-test pattern](https://github.com/onyx-dot-app/onyx/blob/3a2b1db886d9608149a478d0667b0f0ffcb4c683/backend/tests/integration/common_utils/managers/cc_pair.py). The implicit ingestion connector alone does not enable internal search in this release. Onyx uses local Qwen 2.5 through Ollama’s OpenAI-compatible endpoint at `host.docker.internal:11434/v1`. On Linux the container must be able to reach that host alias. Inspect answer text, actual source use and missing-fact handling for each case. Exact-string checks designed for the deterministic renderer are unsuitable for grading Onyx prose. The published policy and synthetic questions support a reproducible technical comparison; an independent employee pilot is still needed to establish time saved or fewer finance tickets.

## Local comparison results

| Same employee task | Structured decision table | English employee API | Onyx CE Standard |
| --- | ---: | ---: | ---: |
| Correct first step | 36/36 with labeled facts | 36/36 | 10/36 |
| Correct first step on held-out scenarios | 12/12 with labeled facts | 12/12 | 2/12 |
| Known above-limit block routed to AP for an exception | 6/6 | 6/6 | 0/6 |
| Correct AP exception after a USD 320 follow-up | No conversation input | 12/12 | 0/12 |

The candidate has hand-reviewed action mappings for these clauses. Onyx receives the same text through its standard index and default Assistant. This measures two application designs with different amounts of policy-specific engineering. The four held-out situations have three phrasings each. In the Onyx run, 25/36 first answers cited the frozen document and 11/15 relevant first answers named both the personal card and Navan Expense. The baseline correctly named the two approvers for all three ordinary off-platform hotel questions. Price comparisons and exception routing drove the difference. A single-operator semantic review counted 8/36 explicit unsupported booking permissions or approval waivers, including 3/12 in the subset with a known required approval. The scorer credited equivalent language and correct conditional guidance. Citation resolution and the next employee action are scored separately.

[Employee API results](../eval/results/hotel_en/quality.json) · [Onyx raw answers](../eval/results/hotel_en/onyx.json) · [Per-answer review, rubric and denominators](../eval/results/hotel_en/onyx-review.json) · [Chromium checks](../eval/results/hotel_en/browser.json) · [Environment and artifact hashes](../eval/results/hotel_en/environment.json)

Use this result to keep a reviewed decision table for this booking decision. Onyx’s connector, document index and conversational search are appropriate for discovering documents across a wider corpus. This run covered one document, one quantized local chat model and author-written questions. It provides no comparison with another model, a tuned Onyx assistant or real employee traffic.

## Reproduce the open-source baseline

The measured backend used the upstream `deployment/docker_compose/docker-compose.yml` at commit `3a2b1db886d9608149a478d0667b0f0ffcb4c683`. Use project name `rag-hotel-onyx`, `IMAGE_TAG=v5.2.2`, basic auth, `WEB_DOMAIN=http://127.0.0.1:18771`, `FILE_STORE_BACKEND=postgres`, an empty `COMPOSE_PROFILES`, and `DISABLE_TELEMETRY=true`. Set fresh local admin secrets. The loopback Compose overlay adds the API port and sets the OpenSearch heap.

```yaml
services:
  api_server:
    ports: ["127.0.0.1:18771:8080"]
  opensearch:
    environment:
      OPENSEARCH_JAVA_OPTS: "-Xms1g -Xmx1g"
```

Start the API, background worker and two official model servers with their declared dependencies. After `/health` succeeds, register the synthetic administrator through the standard local sign-up. The client uses the first account in an empty evaluation instance. Verify the local Ollama tag against the model digest in the environment report before running the comparison. The first and follow-up texts are in the raw output. An exploratory follow-up used a dollar sign. The scored follow-up names USD explicitly and branches from the identical first answer. Model wording can vary between reruns. No outside reviewer verified the semantic labels.

## Interview evidence

| Engineering work | English résumé bullet | Likely follow-up and defense |
| --- | --- | --- |
| Quote ownership and clarification | Built an English hotel-policy assistant that separates conference and Navan quotes, asks for missing tax-inclusive nightly rates, and recalculates the approval step when employees correct a quote. | **Why use a rule-based parser?** One reviewed policy determines the action. Trace each accepted amount to the employee's wording and exercise supplier swaps, stay totals, non-USD quotes and the USD 299/300/301 boundary. The authored prompts do not measure open-domain English comprehension. |
| Evidence lifecycle | Bound employee guidance to authorized PostgreSQL policy revisions and enforced withdrawal across saved answers, source links, and follow-up questions. | **What if someone kept yesterday's URL?** Reading the result or its source rechecks the active employee and policy visibility. A continuation checks the parent again. Demonstrate a real withdrawal inside a rollback-only database transaction and try both employees' sessions. Previously seen text cannot be recalled from someone's memory. |
| Evaluation harness | Compared a structured decision table, an authenticated employee API, and self-hosted Onyx CE on 36 English prompts across 12 scenarios, scoring approval decisions separately from citations and payment instructions. | **Is this a fair comparison?** Both text systems get the same source and questions. The table receives labeled facts. Group the split by scenario, preserve every raw answer and report the local model and the absence of independent annotators. Correct responses for ordinary off-platform hotels are positive controls. |
| Measured service behavior | Load-tested 7,206 employee booking decisions on one WSL2 host with k6, recording 35–38 ms p95 for complete workflows at five tasks per second across three five-minute runs with zero dropped iterations. | **What does a completion count?** One employee task includes submission, result read and an immediate second turn if required. Report dropped iterations and failures next to tail latency. Sign-in is performed before the timed leg. Human response time and maximum sustainable throughput were outside this experiment. |

## Original booking workload

| Offered tasks/s | Completed tasks | Submit p95 (ms) | First guidance p95 (ms) | Final guidance p95 (ms) |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 903 | 15–18 | 22–28 | 36–45 |
| 2 | 1,801 | 15–16 | 21–23 | 36–37 |
| 5 | 4,502 | 15–16 | 21–23 | 35–38 |

Each range covers three five-minute runs on the same six-vCPU WSL2 host. All 7,206 started tasks completed, including 2,400 two-turn tasks. There were zero failed tasks, dropped iterations, timed-out requests or rate-limit rejections. The offered load stopped at five tasks per second. [Aggregated measurements](../eval/results/hotel_en/performance.json) · [Individual runs](../eval/results/hotel_en/load/summary.json)

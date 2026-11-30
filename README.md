# RAG Center · Enterprise Policy Assistant

RAG Center helps employees find the company policy that applies to their situation and open the clause behind the answer. The local pilot covers travel expenses and leave. It runs with synthetic policies, three employee roles, and a deterministic model fixture. You can run the whole demo without a model API key.

## Run the pilot

Use Linux or WSL with Python 3.11, uv, Docker, and Docker Compose v2. The launcher uses loopback ports 18765–18769. The first run downloads dependencies and builds the Elasticsearch image with its Chinese text analyzer.

```bash
git clone https://github.com/shulanXS/rag-center.git
cd rag-center
python3 scripts/policy_pilot.py up
```

The launcher starts the services, migrates PostgreSQL, seeds the policy library, and runs a sign-in and Q&A smoke test. Open the [employee portal](http://127.0.0.1:18765).

| Local account | Demo password | What to try |
| --- | --- | --- |
| `employee` | `demo-employee-only` | Ask about travel or leave, open a citation, and flag an outdated clause. |
| `hr` | `demo-hr-only` | Ask about a travel exception that needs the restricted HR supplement. |
| `admin` | `demo-admin-only` | Review a draft, publish a successor revision, or withdraw a policy in the staff library. |

To stop the pilot while keeping its data, run `python3 scripts/policy_pilot.py stop`.

## Walk through one policy decision

1. Sign in as `employee` and ask **“我下个月去上海出差，住宿上限是多少？”** (“What is my hotel limit for a trip to Shanghai next month?”). The assistant asks for the missing job grade.
2. Enter `P2` in the grade field and submit the same question. Open the citation and check the amount, unit, and effective dates against the source. The seed places a revision change on the first day of the month following the initial setup.
3. Ask **“上海住宿例外如何特殊审批？”** with grade `P2`. The employee receives an insufficient-evidence response. Sign in as `hr` and repeat the question to see the authorized exception and its source.

The revocation drill takes this example one step further. Once HR access is removed, rereading a completed answer checks every policy revision that contributed evidence. A restricted input blocks the whole answer even when the final text did not cite that input.

## How a question becomes an answer

```mermaid
flowchart LR
    Employee[Employee browser] --> API[FastAPI]
    API <-->|OIDC login| IdP[Keycloak in the pilot]
    API -->|Session, grants, job and outbox| PG[(PostgreSQL + pgvector)]
    PG -->|Dispatch due jobs| Dispatcher[Celery dispatcher]
    Dispatcher --> Redis[Redis broker] --> Worker[Celery worker]
    Worker -->|Scoped vector lookup and evidence checks| PG
    Worker -->|Scoped keyword lookup| ES[(Elasticsearch)]
    Worker -->|Approved evidence| Model[Final answer step]
    Worker -->|Answer and evidence record| PG
```

- **Publication.** A knowledge administrator imports Markdown, DOCX, or text-based PDF, reviews the rule against its source, and publishes an indexed revision. PostgreSQL records the effective interval and prevents overlapping published revisions for the same policy and audience. Elasticsearch receives an asynchronous projection.
- **Retrieval.** The worker resolves the employee’s library access and the business date before vector and keyword search. It validates candidate text against PostgreSQL before use. Most questions need one balanced retrieval pass. A clause pointing to an exception can trigger a bounded second pass.
- **Answer and history.** Answers cite a revision, section, and source span. Source views and historical results recheck current permissions and withdrawal status. The enterprise profile requires approved inference destinations for each library and stage.

## Verify a change

With the pilot running, execute the same enterprise scenarios exercised by CI.

```bash
python3 scripts/policy_pilot.py verify
```

| Check | What it exercises |
| --- | --- |
| Sign-in and employee workflow | Three Keycloak roles, five Q&A examples, source access, feedback, and answer ownership |
| Paired evaluation | Thirteen labeled cases covering dates, missing facts, expected evidence, and forbidden evidence. Compares one pass with a bounded second pass and reports a paired bootstrap interval. |
| Failure and authorization drills | Eighteen scenarios including revocation during execution, duplicate job delivery, model timeout, concurrent publication, and withdrawal with a stale search index |
| Load probe | Twelve requests at concurrency four, with queue time, retrieval latency, end-to-end latency, and model call counts |

Reports are written to `eval/reports/policy-pilot/`. In the recorded synthetic run, one pass answered 12 of 13 cases correctly and the bounded workflow answered 13 of 13. The 95% interval for the improvement was 0 to 23.1 percentage points. A clean-install recovery drill restored 25 tables and matched their contents to the snapshot. Real-model quality and production capacity require a separate evaluation on the deploying organization’s policies. [Case definitions](eval/fixtures/policy_acceptance_v2.json) · [Clean-install results](docs/clean-install.json)

## Enterprise deployment

The enterprise profile uses the organization’s OIDC provider, TLS-protected services, per-library model permissions, and an encryption key for uploaded originals. The runbook covers provisioning, staged rollout, evaluation against an approved model, backup, and rollback. [Operations runbook (中文)](docs/enterprise-policy-pilot.md) · [Deployment manifest](ops/policy/enterprise.compose.yml) · [Configuration template](ops/policy/enterprise.env.example)

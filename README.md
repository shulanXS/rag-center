# RAG Center · Employee Knowledge

## Employee knowledge across teams

Search pinned Support and Reliability documentation, ask a question with an employee identity, and open the cited source lines. The independent local service uses port 18965. [Setup, evaluation and measurements](docs/knowledge-rag.md).

## English handbook retrieval and QA

Ask a question across a pinned English handbook, open the evidence behind the answer and supply missing details. The local employee service runs on port 18865. It uses English Elasticsearch BM25, BGE embeddings, pgvector and a local Ollama reader. The evaluation compares retrieval alternatives, audits unsupported answers and replays authorization changes. [Run the handbook service and reproduce the experiments](docs/english-handbook-rag.md).

## English employee hotel pilot

Run the English conference hotel workflow in its own local Compose project. Employees can ask in English, supply a missing quote, correct a price, and open the policy clause behind the decision. [Setup, release checks and measurements](docs/english-hotel-pilot.md).

RAG Center helps employees find the company policy that applies to their situation and open the clause behind the answer. The local pilot covers travel expenses and leave. It runs with synthetic policies, three employee roles, and a deterministic embedding fixture. You can run the whole demo without a model API key.

## Run the original policy pilot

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
    API -->|After commit| Redis
    Dispatcher --> Redis[Redis broker] --> Worker[Celery worker]
    Worker -->|Scoped vector lookup and evidence checks| PG
    Worker -->|Scoped keyword lookup| ES[(Elasticsearch)]
    Worker -->|Reviewed quotations| Render[Local answer rendering]
    Worker -->|Answer and evidence record| PG
```

- **Publication.** A knowledge administrator imports Markdown, DOCX, or text-based PDF, reviews the rule against its source, and publishes an indexed revision. PostgreSQL records the effective interval and prevents overlapping published revisions for the same policy and audience. Elasticsearch receives an asynchronous projection.
- **Retrieval.** The worker resolves the employee’s library access and the business date before vector and keyword search. It validates candidate text against PostgreSQL before use. Most questions need one balanced retrieval pass. An explicit exception reference is resolved by policy code against the currently authorized, effective clauses. An incomplete or ambiguous match produces an insufficient-evidence response.
- **Answer and history.** Answers cite a revision, section, and source span. Source views and historical results recheck current permissions and withdrawal status. The enterprise profile requires approved embedding destinations for each library.

## Verify a change

With the pilot running, exercise the employee API, permissions, source citations and job recovery. Reports are written to `eval/reports/policy-pilot/`.

```bash
python3 scripts/policy_pilot.py verify
```

[Measured results](eval/results/policy_refactor/RESULTS.md) · [Reproduce the experiments](eval/results/policy_refactor/README.md) · [Engineering decisions and interview guide](eval/results/policy_refactor/INTERVIEW.md)

## Enterprise deployment

The enterprise profile uses the organization’s OIDC provider, TLS-protected services, per-library model permissions, and an encryption key for uploaded originals. The runbook covers provisioning, staged rollout, evaluation against an approved model, backup, and rollback. [Operations runbook (中文)](docs/enterprise-policy-pilot.md) · [Deployment manifest](ops/policy/enterprise.compose.yml) · [Configuration template](ops/policy/enterprise.env.example)

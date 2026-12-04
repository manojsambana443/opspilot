# OpsPilot

Event-driven multi-agent incident response for Kubernetes.

An alert fires, it goes onto AWS SQS, and a LangGraph workflow of specialist agents works out what is wrong and proposes one safe fix. A human approves it, and a Celery worker carries it out. The focus is on what happens when things go wrong around the agents: duplicate alerts, a worker dying mid-run, an LLM provider going down, a model suggesting something dangerous, and prompt injection hidden in log lines.

```
Alertmanager ──► FastAPI ──► MongoDB (incident, outbox) ──► SQS ──► worker(s) ──► LangGraph
   webhook        /v1/alerts                                │  DLQ     │ Redis          │
                                                            │          │ idempotency    ▼
                                                            ▼          │        router agent
                                                        redrive API    │      ┌──────┼───────┐
                                                                       │   logs   k8s diag  runbook RAG
                                                                       │      └──────┼───────┘
                                                                       │       remediation agent
                                                                       │             │
                                         human approves via API ◄──────┴── awaiting_approval
                                                   │
                                          Celery (Redis broker) ──► Kubernetes (dry run by default)
```

More detail on each decision is in [docs/architecture.md](docs/architecture.md).

## What it does

**Ingestion (FastAPI)**
- Takes Alertmanager webhooks and validates them with Pydantic.
- Deduplicates by alert fingerprint and start time, so Alertmanager re-sending the same alert doesn't create a second incident.
- Uses an outbox-style write. The incident is saved first, then published to SQS. If the publish fails, the worker's relay loop publishes it later, so an alert is never lost.

**Delivery (SQS)**
- Workers long-poll SQS.
- A Redis idempotency guard (`SET NX` with a TTL) makes sure an incident is analysed once, even with duplicate deliveries and several workers competing.
- When processing fails, the claim is released and the message comes back after the visibility timeout. After 3 attempts SQS moves it to the DLQ.
- An admin endpoint replays the DLQ after a fix.

**Agents (LangGraph)**
- A router agent classifies the incident and picks which specialists to run.
- The specialists run in parallel:
  - a log analyst
  - a Kubernetes diagnostics agent with read-only pod status and events
  - a runbook retrieval agent using BM25 over the `runbooks/` folder
- A remediation agent proposes exactly one action.

**Guardrails**
- Log text is untrusted input. It's truncated and stripped of control characters, and lines that read like instructions to a model are redacted before any LLM sees them.
- Every proposal is checked against an action allowlist with parameter bounds. Anything else is downgraded to "escalate to on-call".

**LLM gateway**
- Groq first, Gemini second, each behind its own circuit breaker.
- JSON output is validated against a schema, with one repair retry.
- Token usage is recorded on every incident.
- If no provider is configured or all are down, deterministic rules take over, so the pipeline still produces an answer.

**Human in the loop**
- Incidents stop at `awaiting_approval`.
- Approve and reject are API-key protected, and state changes are enforced by a transition table with conditional updates, so there are no double approvals or backwards moves.

**Remediation (Celery)**
- Runs with `acks_late`, retries with exponential backoff and jitter on transient Kubernetes API errors, and fails permanently on logic errors.
- It's idempotent, so a redelivered task for a finished incident is a no-op.
- Dry run is the default.

**Observability**
- JSON logs.
- Prometheus metrics for alerts, queue outcomes, per-agent latency, LLM calls and tokens by provider, and remediations.

**Evals**
- A golden set of 20 labelled incidents, including one with a prompt injection in the logs.
- CI fails the build if category accuracy, action accuracy or runbook hit rate drops below 0.9.

## Run it locally (free, no AWS account)

```bash
cp .env.example .env          # optional: add a free Groq or Gemini key
docker compose up --build -d  # API, 2 SQS workers, Celery, ElasticMQ (SQS API), Mongo, Redis
python scripts/demo.py        # sends an alert, waits for the agents, approves, waits for remediation
```

ElasticMQ implements the SQS API, so the same boto3 code runs locally and against real SQS. The worker runs with 2 replicas on purpose, to exercise the idempotency guard.

Prometheus and Grafana: `docker compose --profile observability up -d`, then open http://localhost:9090.

## Tests

```bash
pip install -r requirements-dev.txt
pytest -q                                  # unit tests (moto, fakeredis, mongomock)
OPSPILOT_IT=1 pytest tests/integration -q  # needs a real SQS API and Redis, see the file header
python evals/run_eval.py --rules-only      # agent evaluation on the golden set
```

The integration tests run against a real SQS API and a real Redis. They cover:
- two workers competing for 6 incidents plus one duplicate delivery, where each incident is analysed exactly once
- a poison message that fails 3 times, lands in the DLQ, gets redriven, and is processed after the "fix"

## Deploying to AWS

`infra/terraform` creates:
- the SQS queue and DLQ with a redrive policy, plus a CloudWatch alarm on DLQ depth
- an ECR repository with scan on push
- a Secrets Manager secret
- an EKS cluster with a spot node group
- an IRSA role so pods reach SQS without static keys

`deploy/helm/opspilot` deploys the API, workers and Celery. The agents use a read-only ClusterRole, and the remediation worker uses a separate Role that can only patch deployments in listed namespaces. KEDA scales the workers on SQS queue depth, because agents mostly wait on LLM calls and CPU is a poor scaling signal.

```bash
terraform -chdir=infra/terraform init && terraform -chdir=infra/terraform apply
# build and push the image to the ECR repo from the output, then:
helm upgrade --install opspilot deploy/helm/opspilot -n opspilot --create-namespace \
  --set image.repository=<ecr_repository_url> --set irsaRoleArn=<opspilot_irsa_role_arn>
terraform -chdir=infra/terraform destroy   # EKS bills hourly, tear it down after testing
```

Set `create_eks=false` to create only SQS, ECR and IAM.

## Project layout

```
src/opspilot/
  api/main.py            FastAPI: webhook, incidents, approve/reject, DLQ redrive, health, metrics
  agents/graph.py        LangGraph workflow (router, parallel specialists, remediation)
  agents/rules.py        deterministic fallback used when no LLM is available
  llm/gateway.py         provider fallback, circuit breaker, JSON repair, token accounting
  guardrails.py          untrusted input sanitising, action allowlist
  worker/consumer.py     SQS consumer, idempotency, outbox relay, graceful shutdown
  worker/celery_app.py   remediation task with retries and backoff
  remediation/actions.py what each action changes in Kubernetes
  store.py               MongoDB persistence with a status transition table
  queue.py               SQS wrapper (main queue, DLQ, redrive)
runbooks/                runbooks the retrieval agent searches
evals/                   golden incidents and the eval runner
infra/terraform/         AWS infrastructure
deploy/helm/opspilot/    Kubernetes deployment
```

## What I'd add next

- LangGraph checkpointing, so a long analysis can resume mid-graph after a crash. Today a retry restarts the analysis from the beginning, which is safe because the agents are read-only.
- OpenTelemetry traces across API, queue, worker and each agent node, plus LLM traces in Langfuse.
- Vector search for runbooks once there are more than a few dozen.
- Load test numbers on EKS.

# Architecture notes

These are the decisions I made and why, in the order a request flows through the system.

## 1. Why a queue between the webhook and the agents

An agent run takes seconds and depends on an external LLM. Alertmanager expects a fast response and retries on failure. If the webhook ran the agents inline, an LLM outage would turn into webhook timeouts, Alertmanager retries and duplicate work. With SQS in between:

- the webhook answers in milliseconds with 202
- bursts (one bad deploy can fire dozens of alerts) queue up instead of overloading the workers
- workers scale on queue depth (KEDA), not CPU
- failed messages retry on their own, and repeated failures end up in a DLQ instead of being lost

## 2. Not losing alerts: outbox write

There are two writes: the incident in Mongo and the message in SQS. If the API crashes between them, the incident exists but nobody will ever process it. The incident is saved with `published=false` and only flipped to `true` after the SQS send succeeds. The worker runs a relay every 15 seconds that publishes anything still unpublished after 30 seconds.

I didn't use a transaction across Mongo and SQS because there isn't one. The relay makes the system at-least-once, and the next section makes at-least-once safe.

## 3. Processing exactly once on top of at-least-once delivery

SQS can deliver a message more than once. Two workers can also hold the same message if a visibility timeout expires mid-run. The worker claims `analyze:<incident_id>` in Redis before doing anything:

| Redis key state      | Meaning                    | Worker does                                      |
|----------------------|----------------------------|--------------------------------------------------|
| set NX succeeds      | nobody has it              | run the agents                                   |
| `processing`         | another worker is on it    | leave the message alone                          |
| `done`               | already finished           | delete the message (duplicate)                   |

The `processing` TTL equals the SQS visibility timeout. If a worker dies, the claim and the message become available again at roughly the same time.

There's a second layer in Mongo. Status changes go through a transition table, and every update is conditional on the current status (`find_one_and_update` with the old status in the filter). A stale or duplicate message can't move an incident backwards, and two approvals can't both succeed.

## 4. Failure handling

| Failure                         | What happens                                                                                          |
|---------------------------------|-------------------------------------------------------------------------------------------------------|
| LLM provider timeout or error   | the gateway tries the next provider; after N failures its circuit opens for 60s                        |
| all LLM providers down          | deterministic rules produce the classification and proposal; the incident records `rules` as provider |
| model returns invalid JSON      | one repair call with the validation error; if it still fails, the next provider                       |
| model proposes an unsafe action | the guardrail replaces it with `escalate_to_oncall` and records why                                    |
| worker crashes mid-analysis     | claim TTL and visibility timeout expire, another worker retries from the start                         |
| analysis fails 3 times          | SQS moves the message to the DLQ, the incident is marked failed, the CloudWatch alarm fires           |
| bug fixed                       | `POST /v1/admin/dlq/redrive` replays the DLQ, the worker re-queues the failed incident                |
| Kubernetes API error in fix     | Celery retries with exponential backoff and jitter, up to 4 times                                     |

## 5. Why both SQS and Celery

They do different jobs:

- **SQS** carries external events. It has to absorb bursts, has a managed DLQ, and KEDA can scale on it.
- **Celery** runs the one side-effecting step, triggered by our own API after approval. Celery gives retries with backoff, `acks_late` and task state with very little code.

## 6. Agent design

- The router decides which specialists to run per category, so disk pressure skips the log analyst. Specialists run in the same LangGraph step and write to `findings` through a list reducer, which is what lets them run in parallel without overwriting each other.
- The Kubernetes diagnostics agent doesn't call an LLM. It returns structured data (restart count, termination reasons, rollout events) that the remediation agent and the rules can use directly. Not everything in an agent system needs a model call.
- The remediation agent can only choose from 5 actions with bounded parameters. The model suggests and code decides.

## 7. Security

- Logs are attacker-controlled input. They're sanitised, wrapped in `<untrusted_logs>` tags, and the system prompt says that content is data. The allowlist is the real protection; the sanitising lowers the odds of a bad proposal reaching the allowlist at all. The golden set has a case with an injection attempt in the logs.
- The agents' ServiceAccount is read-only. The remediation worker has its own ServiceAccount with `patch` on deployments, only in the namespaces listed in Helm values.
- AWS access comes from IRSA, not static keys. Secrets come from Secrets Manager.
- The container runs as a non-root user.

## 8. Known limits

- A retry restarts the analysis from the first node. That's fine because the analysis is read-only, but it costs extra LLM tokens. LangGraph checkpointing would fix this.
- The rules fallback scores well on the golden set because I wrote both. Treat that score as a regression baseline, not a measure of real-world accuracy. The meaningful number is the eval run with an LLM provider configured.
- Runbook retrieval is BM25. That's good for a small set of runbooks with distinctive vocabulary. Vector search would help once there are many overlapping runbooks.

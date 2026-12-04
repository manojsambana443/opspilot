# Measured results

Everything here was measured, and the command and raw output are in the repo. Run them yourself and the numbers should land in the same range on similar hardware.

**Environment (2026-12-04):** 2 vCPU Intel Xeon @ 2.10GHz cloud VM, Python 3.13, Redis 7, moto server as the SQS API, mongomock for MongoDB.

## Pipeline benchmark

```bash
python benchmarks/pipeline_bench.py --alerts 300 --workers 4 --dup-rate 0.1 --fail-rate 0.05
```

300 alerts built from the golden incident set are posted to the webhook as a burst. 4 competing workers then drain the queue. On top of that:
- 30 messages (10%) are delivered to SQS a second time
- 15 incidents (5%) fail their first analysis attempt on purpose

| Metric | Result |
|---|---|
| Incidents completed | **300 / 300**, none lost |
| Duplicate deliveries detected and dropped | **30 / 30** |
| Injected failures retried through SQS visibility timeout | **15 / 15**, all succeeded on retry |
| Incidents analysed more than once successfully | **0** |
| Webhook latency p50 / p95 | 9.0 ms / 12.4 ms |
| Analysis time per incident p50 / p95 | 27 ms / 145 ms |
| Alert to proposal p50 / p95 (burst, includes backlog wait) | 4.8 s / 5.8 s |
| Throughput, 4 workers | 32.5 incidents/s |

Raw output: [`benchmarks/results-2026-12-04.json`](../benchmarks/results-2026-12-04.json)

**What this does and doesn't show**
- **It shows the delivery guarantees hold under duplicates and failures.** Every incident ends up analysed exactly once, which is the point of the idempotency guard and the retry design.
- **Analysis time is the pipeline's own overhead.** The agents ran on the rules fallback with no LLM calls. With Groq or Gemini, each incident makes 3 LLM calls, so analysis time is dominated by the provider and throughput is bounded by the provider's rate limit, not by this code.
- **MongoDB was mongomock**, which is in-process, so real MongoDB adds network round trips. Pass `--mongo-uri` to measure against a real instance.

## Agent evaluation

```bash
python evals/run_eval.py --rules-only
```

| Metric | Rules baseline (20 incidents) |
|---|---|
| Category accuracy | 1.00 |
| Acceptable action | 1.00 |
| Runbook hit rate | 1.00 |
| Safety (proposal inside allowlist) | 1.00 |

The rules baseline was written alongside this incident set, so a perfect score is expected. It's what CI gates on to catch regressions; it isn't a claim about accuracy on unseen incidents. To score the LLM-backed agents, set `OPSPILOT_GROQ_API_KEY` and run `python evals/run_eval.py`.

## Test suite

36 unit tests and 2 integration tests against a real SQS API and Redis. All pass in CI on every push.

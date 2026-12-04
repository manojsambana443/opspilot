"""Pipeline benchmark: webhook -> SQS -> competing workers -> agents -> awaiting approval.

What it measures
  * webhook latency (p50/p95) for Alertmanager posts
  * end to end time from alert received to proposal ready (p50/p95), queue wait included
  * throughput with N competing workers
  * exactly-once: duplicate SQS deliveries and injected transient failures must still end
    with every incident analysed exactly once

What it does NOT measure
  * LLM latency. Agents run on the rules fallback, so this is the cost of the pipeline
    itself. With an LLM, analysis time is dominated by the provider (seconds per call).

Needs a real SQS API and Redis:
    docker run -d -p 5055:5000 motoserver/moto
    docker run -d -p 6390:6379 redis:7-alpine
    python benchmarks/pipeline_bench.py --alerts 300 --workers 4 --dup-rate 0.1 --fail-rate 0.05
MongoDB is mongomock unless --mongo-uri is given.
"""

import argparse
import copy
import json
import random
import statistics
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import boto3  # noqa: E402
import mongomock  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from pymongo import MongoClient  # noqa: E402
from redis import Redis  # noqa: E402

from opspilot import deps  # noqa: E402
from opspilot.agents.graph import build_graph  # noqa: E402
from opspilot.api.main import app  # noqa: E402
from opspilot.config import Settings  # noqa: E402
from opspilot.idempotency import IdempotencyGuard  # noqa: E402
from opspilot.llm.gateway import LLMGateway  # noqa: E402
from opspilot.models import IncidentStatus  # noqa: E402
from opspilot.queue import IncidentQueue  # noqa: E402
from opspilot.store import IncidentStore  # noqa: E402
from opspilot.tools.k8s import FixtureK8sReader  # noqa: E402
from opspilot.worker.consumer import IncidentWorker  # noqa: E402


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    return s[min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))]


class FlakyGraph:
    """Wraps the real graph and fails the first attempt for a fraction of incidents."""

    def __init__(self, inner, fail_ids: set[str]):
        self.inner, self.fail_ids, self.lock = inner, set(fail_ids), threading.Lock()

    def invoke(self, state):
        with self.lock:
            fail = state["incident_id"] in self.fail_ids
            self.fail_ids.discard(state["incident_id"])
        if fail:
            raise TimeoutError("injected transient failure")
        return self.inner.invoke(state)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--alerts", type=int, default=300)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--dup-rate", type=float, default=0.1)
    ap.add_argument("--fail-rate", type=float, default=0.05)
    ap.add_argument("--sqs-endpoint", default="http://localhost:5055")
    ap.add_argument("--redis-url", default="redis://localhost:6390/3")
    ap.add_argument("--mongo-uri", default=None)
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--json-out", default=None)
    args = ap.parse_args()
    random.seed(7)

    run = str(int(time.time()))
    s = Settings(sqs_endpoint_url=args.sqs_endpoint, aws_region="us-east-1", sqs_wait_seconds=1,
                 sqs_visibility_timeout=3, sqs_queue_name=f"bench-{run}", sqs_dlq_name=f"bench-{run}-dlq",
                 api_key="bench")
    queue = IncidentQueue(s, client=boto3.client("sqs", region_name="us-east-1", endpoint_url=args.sqs_endpoint,
                                                 aws_access_key_id="x", aws_secret_access_key="x"))
    queue.ensure_queues(max_receive_count=5)
    redis = Redis.from_url(args.redis_url)
    redis.flushdb()
    mongo = MongoClient(args.mongo_uri, tz_aware=True) if args.mongo_uri else mongomock.MongoClient(tz_aware=True)
    store = IncidentStore(mongo, f"bench_{run}")
    store.ensure_indexes()

    app.dependency_overrides[deps.get_store] = lambda: store
    app.dependency_overrides[deps.get_queue] = lambda: queue
    client = TestClient(app)

    base = json.loads((ROOT / "fixtures/alerts/crashloop_payments.json").read_text())
    golden = [json.loads(line)["alert"] for line in (ROOT / "evals/golden_incidents.jsonl").read_text().splitlines()]

    # ---- ingest ----
    webhook_ms, ids = [], []
    for i in range(args.alerts):
        p = copy.deepcopy(base)
        p["alerts"][0] = copy.deepcopy(golden[i % len(golden)])
        p["alerts"][0]["fingerprint"] = f"bench-{i}"
        t = time.perf_counter()
        r = client.post("/v1/alerts/alertmanager", json=p)
        webhook_ms.append((time.perf_counter() - t) * 1000)
        ids.append(r.json()["incidents"][0]["incident_id"])
    dups = random.sample(ids, int(len(ids) * args.dup_rate))
    for inc_id in dups:  # simulate SQS delivering the same message twice
        queue.publish("analyze", {"incident_id": inc_id})
    fail_ids = set(random.sample(ids, int(len(ids) * args.fail_rate)))

    # ---- process ----
    graph = FlakyGraph(build_graph(LLMGateway([]), FixtureK8sReader()), fail_ids)
    results: list[str] = []
    lock = threading.Lock()
    stop = threading.Event()

    def worker_loop():
        w = IncidentWorker(s, queue, store, IdempotencyGuard(redis, s.sqs_visibility_timeout, 3600), graph)
        while not stop.is_set():
            for m in queue.receive():
                res = w.handle(m)
                with lock:
                    results.append(res)

    t0 = time.perf_counter()
    threads = [threading.Thread(target=worker_loop, daemon=True) for _ in range(args.workers)]
    [t.start() for t in threads]
    deadline = time.time() + args.timeout
    while time.time() < deadline:
        done = sum(1 for i in ids if store.get(i).status is IncidentStatus.AWAITING_APPROVAL)
        if done == len(ids):
            break
        time.sleep(0.5)
    wall = time.perf_counter() - t0
    stop.set()
    [t.join(timeout=5) for t in threads]

    # ---- results ----
    incs = [store.get(i) for i in ids]
    finished = [x for x in incs if x.status is IncidentStatus.AWAITING_APPROVAL]
    e2e, analysis = [], []
    for x in finished:
        end = next(h["at"] for h in x.history if h["to"] == "awaiting_approval")
        start = [h["at"] for h in x.history if h["to"] == "analyzing"][-1]
        e2e.append((end - x.created_at).total_seconds())
        analysis.append((end - start).total_seconds() * 1000)
    report = {
        "alerts": args.alerts,
        "workers": args.workers,
        "duplicate_deliveries_injected": len(dups),
        "transient_failures_injected": len(fail_ids),
        "completed": len(finished),
        "lost": len(ids) - len(finished),
        "duplicates_detected_and_dropped": results.count("duplicate"),
        "errors_retried": results.count("error"),
        "incidents_with_extra_successful_analysis": sum(
            1 for x in finished if x.attempts - (1 if x.id in fail_ids else 0) > 1),
        "webhook_ms_p50": round(pct(webhook_ms, 50), 1),
        "webhook_ms_p95": round(pct(webhook_ms, 95), 1),
        "analysis_ms_p50": round(pct(analysis, 50), 1),
        "analysis_ms_p95": round(pct(analysis, 95), 1),
        # burst scenario: every alert is posted before the workers start, so this includes backlog wait
        "alert_to_proposal_s_p50": round(pct(e2e, 50), 2),
        "alert_to_proposal_s_p95": round(pct(e2e, 95), 2),
        "wall_seconds": round(wall, 1),
        "throughput_incidents_per_s": round(len(finished) / wall, 1) if wall else 0,
        "mean_attempts": round(statistics.mean(x.attempts for x in finished), 3) if finished else 0,
        "mongo": "real" if args.mongo_uri else "mongomock",
        "llm": "rules fallback (no LLM calls)",
    }
    print(json.dumps(report, indent=2))
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(report, indent=2))
    ok = report["lost"] == 0 and report["incidents_with_extra_successful_analysis"] == 0
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

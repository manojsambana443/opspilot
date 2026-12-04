"""Integration test against a real SQS API (moto server or ElasticMQ) and a real Redis.

Runs in CI with service containers. Locally:
    docker run -d -p 5055:5000 motoserver/moto
    docker run -d -p 6390:6379 redis:7-alpine
    OPSPILOT_IT=1 pytest tests/integration -q
Mongo is mongomock here; the Mongo layer is covered by its own tests.
"""

import copy
import json
import os
import threading
import time

import boto3
import mongomock
import pytest
from redis import Redis

from opspilot.agents.graph import build_graph
from opspilot.config import Settings
from opspilot.idempotency import IdempotencyGuard
from opspilot.llm.gateway import LLMGateway
from opspilot.models import Alert, AlertmanagerPayload, Incident, IncidentStatus
from opspilot.queue import IncidentQueue
from opspilot.store import IncidentStore
from opspilot.tools.k8s import FixtureK8sReader
from opspilot.worker.consumer import IncidentWorker

pytestmark = pytest.mark.skipif(os.getenv("OPSPILOT_IT") != "1", reason="integration tests need OPSPILOT_IT=1")

SQS_URL = os.getenv("IT_SQS_ENDPOINT", "http://localhost:5055")
REDIS_URL = os.getenv("IT_REDIS_URL", "redis://localhost:6390/0")


@pytest.fixture
def env(crashloop_payload):
    suffix = str(int(time.time() * 1000))
    s = Settings(sqs_endpoint_url=SQS_URL, aws_region="us-east-1", sqs_wait_seconds=1,
                 sqs_visibility_timeout=2, sqs_queue_name=f"it-{suffix}", sqs_dlq_name=f"it-{suffix}-dlq")
    q = IncidentQueue(s, client=boto3.client("sqs", region_name="us-east-1", endpoint_url=SQS_URL))
    q.ensure_queues(max_receive_count=3)
    r = Redis.from_url(REDIS_URL)
    r.flushdb()
    store = IncidentStore(mongomock.MongoClient(tz_aware=True), "it")
    store.ensure_indexes()
    return s, q, r, store


def _seed(store, q, payload, n):
    ids = []
    for i in range(n):
        p = copy.deepcopy(payload)
        p["alerts"][0]["fingerprint"] = f"fp{i}"
        alert = Alert.from_alertmanager(AlertmanagerPayload.model_validate(p).alerts[0])
        inc = Incident(id=Incident.make_id(alert.dedup_key), dedup_key=alert.dedup_key, alert=alert)
        store.create_if_absent(inc)
        q.publish("analyze", {"incident_id": inc.id})
        ids.append(inc.id)
    return ids


def test_two_competing_workers_process_each_incident_once(env, crashloop_payload):
    s, q, r, store = env
    ids = _seed(store, q, crashloop_payload, 6)
    q.publish("analyze", {"incident_id": ids[0]})  # duplicate delivery
    graph = build_graph(LLMGateway([]), FixtureK8sReader())
    workers = [IncidentWorker(s, q, store, IdempotencyGuard(r, 30, 3600), graph) for _ in range(2)]
    results: list[str] = []

    def loop(w):
        for _ in range(4):
            for m in q.receive():
                results.append(w.handle(m))

    threads = [threading.Thread(target=loop, args=(w,)) for w in workers]
    [t.start() for t in threads]
    [t.join() for t in threads]

    assert results.count("ok") == 6 and results.count("duplicate") == 1
    assert all(store.get(i).attempts == 1 for i in ids)
    assert all(store.get(i).status is IncidentStatus.AWAITING_APPROVAL for i in ids)


def test_poison_message_goes_to_dlq_and_redrive_recovers(env, crashloop_payload):
    s, q, r, store = env
    (inc_id,) = _seed(store, q, crashloop_payload, 1)

    class Broken:
        def invoke(self, _):
            raise RuntimeError("llm provider down")

    broken = IncidentWorker(s, q, store, IdempotencyGuard(r, 1, 3600), Broken())
    for _ in range(8):
        for m in q.receive():
            broken.handle(m)
        time.sleep(1.2)
    assert q.depth() == {"main": 0, "dlq": 1}
    assert store.get(inc_id).status is IncidentStatus.FAILED

    assert q.redrive_dlq() == 1
    healthy = IncidentWorker(s, q, store, IdempotencyGuard(r, 30, 3600),
                             build_graph(LLMGateway([]), FixtureK8sReader()))
    for _ in range(3):
        for m in q.receive():
            healthy.handle(m)
    assert store.get(inc_id).status is IncidentStatus.AWAITING_APPROVAL
    json.dumps(store.get(inc_id).model_dump(mode="json"))  # serialisable for the API

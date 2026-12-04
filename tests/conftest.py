import json
import os
from pathlib import Path

import boto3
import fakeredis
import mongomock
import pytest
from moto import mock_aws

os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ["OPSPILOT_API_KEY"] = "test-key"
os.environ["OPSPILOT_CELERY_BROKER_URL"] = "memory://"
os.environ["OPSPILOT_CELERY_RESULT_BACKEND"] = "cache+memory://"

from opspilot.agents.graph import build_graph  # noqa: E402
from opspilot.config import Settings  # noqa: E402
from opspilot.idempotency import IdempotencyGuard  # noqa: E402
from opspilot.llm.gateway import LLMGateway  # noqa: E402
from opspilot.models import AlertmanagerPayload  # noqa: E402
from opspilot.queue import IncidentQueue  # noqa: E402
from opspilot.store import IncidentStore  # noqa: E402
from opspilot.tools.k8s import FixtureK8sReader  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def settings() -> Settings:
    return Settings(api_key="test-key", sqs_wait_seconds=0, aws_region="us-east-1")


@pytest.fixture
def queue(settings):
    with mock_aws():
        q = IncidentQueue(settings, client=boto3.client("sqs", region_name="us-east-1"))
        q.ensure_queues(max_receive_count=3)
        yield q


@pytest.fixture
def store():
    s = IncidentStore(mongomock.MongoClient(tz_aware=True), "opspilot_test")
    s.ensure_indexes()
    return s


@pytest.fixture
def redis():
    return fakeredis.FakeRedis()


@pytest.fixture
def guard(redis):
    return IdempotencyGuard(redis, processing_ttl=60, done_ttl=3600)


@pytest.fixture
def graph():
    return build_graph(LLMGateway([]), FixtureK8sReader())


@pytest.fixture
def crashloop_payload() -> dict:
    return json.loads((ROOT / "fixtures/alerts/crashloop_payments.json").read_text())


@pytest.fixture
def am_payload(crashloop_payload) -> AlertmanagerPayload:
    return AlertmanagerPayload.model_validate(crashloop_payload)

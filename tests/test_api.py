import pytest
from fastapi.testclient import TestClient

from opspilot.api.main import app
from opspilot.deps import get_queue, get_store
from opspilot.models import IncidentStatus


@pytest.fixture
def client(store, queue):
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_queue] = lambda: queue
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_alert_creates_incident_and_publishes(client, queue, store, crashloop_payload):
    r = client.post("/v1/alerts/alertmanager", json=crashloop_payload)
    assert r.status_code == 202
    body = r.json()
    assert body["accepted"] == 1
    inc = body["incidents"][0]
    assert inc["created"] and inc["published"]

    saved = store.get(inc["incident_id"])
    assert saved.status is IncidentStatus.QUEUED
    assert saved.alert.service == "payments-api"
    assert queue.depth()["main"] == 1


def test_same_alert_twice_is_deduplicated(client, queue, crashloop_payload):
    first = client.post("/v1/alerts/alertmanager", json=crashloop_payload).json()
    second = client.post("/v1/alerts/alertmanager", json=crashloop_payload).json()
    assert first["incidents"][0]["incident_id"] == second["incidents"][0]["incident_id"]
    assert second["incidents"][0]["created"] is False
    assert queue.depth()["main"] == 1  # not published again


def test_resolved_alerts_are_ignored(client, crashloop_payload):
    crashloop_payload["alerts"][0]["status"] = "resolved"
    body = client.post("/v1/alerts/alertmanager", json=crashloop_payload).json()
    assert body["accepted"] == 0 and body["skipped_resolved"] == 1


def test_publish_failure_leaves_incident_for_outbox(client, queue, store, crashloop_payload, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("sqs down")

    monkeypatch.setattr(queue, "publish", boom)
    body = client.post("/v1/alerts/alertmanager", json=crashloop_payload).json()
    inc = store.get(body["incidents"][0]["incident_id"])
    assert body["incidents"][0]["published"] is False
    assert inc.published is False  # relay will publish it later


def test_invalid_payload_rejected(client):
    assert client.post("/v1/alerts/alertmanager", json={"alerts": "nope"}).status_code == 422


def test_approve_requires_api_key(client, crashloop_payload):
    inc_id = client.post("/v1/alerts/alertmanager", json=crashloop_payload).json()["incidents"][0]["incident_id"]
    r = client.post(f"/v1/incidents/{inc_id}/approve", json={"approver": "manoj"})
    assert r.status_code == 401


def test_cannot_approve_before_analysis(client, crashloop_payload):
    inc_id = client.post("/v1/alerts/alertmanager", json=crashloop_payload).json()["incidents"][0]["incident_id"]
    r = client.post(f"/v1/incidents/{inc_id}/approve", json={"approver": "manoj"},
                    headers={"X-API-Key": "test-key"})
    assert r.status_code == 409


def test_unknown_incident_404(client):
    assert client.get("/v1/incidents/inc_missing").status_code == 404


def test_second_approval_gets_conflict(client, store, crashloop_payload, monkeypatch):
    from opspilot.models import RemediationProposal
    from opspilot.worker import celery_app

    monkeypatch.setattr(celery_app.execute_remediation, "delay", lambda *a: type("T", (), {"id": "t1"})())
    inc_id = client.post("/v1/alerts/alertmanager", json=crashloop_payload).json()["incidents"][0]["incident_id"]
    store.transition(inc_id, IncidentStatus.ANALYZING)
    store.transition(inc_id, IncidentStatus.AWAITING_APPROVAL,
                     proposal=RemediationProposal(action="restart_deployment", rationale="r").model_dump())
    hdr = {"X-API-Key": "test-key"}
    first = client.post(f"/v1/incidents/{inc_id}/approve", json={"approver": "a"}, headers=hdr)
    second = client.post(f"/v1/incidents/{inc_id}/approve", json={"approver": "b"}, headers=hdr)
    assert first.status_code == 200 and second.status_code == 409

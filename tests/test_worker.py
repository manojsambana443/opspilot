from opspilot.models import Alert, Incident, IncidentStatus
from opspilot.worker.consumer import IncidentWorker


def _seed(store, queue, am_payload) -> str:
    alert = Alert.from_alertmanager(am_payload.alerts[0])
    inc = Incident(id=Incident.make_id(alert.dedup_key), dedup_key=alert.dedup_key, alert=alert)
    store.create_if_absent(inc)
    queue.publish("analyze", {"incident_id": inc.id})
    store.mark_published(inc.id)
    return inc.id


def test_message_is_analysed_and_deleted(settings, queue, store, guard, graph, am_payload):
    inc_id = _seed(store, queue, am_payload)
    worker = IncidentWorker(settings, queue, store, guard, graph)

    results = [worker.handle(m) for m in queue.receive()]

    assert results == ["ok"]
    inc = store.get(inc_id)
    assert inc.status is IncidentStatus.AWAITING_APPROVAL
    assert inc.category.value == "crashloop"
    assert inc.proposal.action in {"restart_deployment", "rollback_deployment"}
    assert {f.agent for f in inc.findings} == {"log_analyst", "k8s_diagnostics", "runbook_agent"}
    assert [h["to"] for h in inc.history] == ["analyzing", "awaiting_approval"]
    assert queue.depth()["main"] == 0


def test_duplicate_delivery_is_skipped(settings, queue, store, guard, graph, am_payload):
    inc_id = _seed(store, queue, am_payload)
    queue.publish("analyze", {"incident_id": inc_id})  # SQS delivered it twice
    worker = IncidentWorker(settings, queue, store, guard, graph)

    results = []
    for _ in range(2):
        results += [worker.handle(m) for m in queue.receive()]

    assert sorted(results) == ["duplicate", "ok"]
    assert store.get(inc_id).attempts == 1  # agents ran once


def test_failure_keeps_message_and_releases_claim(settings, queue, store, guard, am_payload):
    inc_id = _seed(store, queue, am_payload)

    class BrokenGraph:
        def invoke(self, _):
            raise TimeoutError("llm timed out")

    worker = IncidentWorker(settings, queue, store, guard, BrokenGraph())
    assert [worker.handle(m) for m in queue.receive()] == ["error"]

    # message not deleted, claim released so the retry can run
    assert guard.claim(f"analyze:{inc_id}").value == "claimed"
    assert store.get(inc_id).status is IncidentStatus.ANALYZING


def test_incident_marked_failed_on_last_attempt(settings, queue, store, guard, am_payload):
    inc_id = _seed(store, queue, am_payload)

    class BrokenGraph:
        def invoke(self, _):
            raise RuntimeError("boom")

    worker = IncidentWorker(settings, queue, store, guard, BrokenGraph())
    msg = queue.receive()[0]
    msg.receive_count = 3
    worker.handle(msg)
    assert store.get(inc_id).status is IncidentStatus.FAILED


def test_outbox_relay_publishes_stuck_incidents(settings, queue, store, guard, graph, am_payload):
    alert = Alert.from_alertmanager(am_payload.alerts[0])
    inc = Incident(id=Incident.make_id(alert.dedup_key), dedup_key=alert.dedup_key, alert=alert)
    store.create_if_absent(inc)  # saved, never published

    settings.outbox_relay_after_seconds = -1
    worker = IncidentWorker(settings, queue, store, guard, graph)
    assert worker.relay_outbox() == 1
    assert store.get(inc.id).published is True
    assert queue.depth()["main"] == 1


def test_malformed_message_dropped(settings, queue, store, guard, graph):
    queue.publish("something_else", {})
    worker = IncidentWorker(settings, queue, store, guard, graph)
    assert [worker.handle(m) for m in queue.receive()] == ["dropped"]

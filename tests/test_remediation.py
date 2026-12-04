from opspilot.models import Alert, Incident, IncidentStatus, RemediationProposal
from opspilot.rag.runbooks import get_index
from opspilot.remediation.actions import plan_patch
from opspilot.worker import celery_app as tasks


def _awaiting(store, am_payload, action="restart_deployment") -> str:
    alert = Alert.from_alertmanager(am_payload.alerts[0])
    inc = Incident(id=Incident.make_id(alert.dedup_key), dedup_key=alert.dedup_key, alert=alert)
    store.create_if_absent(inc)
    store.transition(inc.id, IncidentStatus.ANALYZING)
    store.transition(inc.id, IncidentStatus.AWAITING_APPROVAL,
                     proposal=RemediationProposal(action=action, target="payments-api", rationale="r").model_dump())
    store.transition(inc.id, IncidentStatus.APPROVED, note="approved by test")
    return inc.id


def test_remediation_task_dry_run_resolves(store, am_payload, monkeypatch):
    monkeypatch.setattr(tasks, "get_store", lambda: store)
    inc_id = _awaiting(store, am_payload)
    result = tasks.execute_remediation.apply(args=[inc_id]).get()
    assert result["dry_run"] is True
    inc = store.get(inc_id)
    assert inc.status is IncidentStatus.RESOLVED
    assert inc.remediation_result["action"] == "restart_deployment"


def test_remediation_task_is_idempotent(store, am_payload, monkeypatch):
    monkeypatch.setattr(tasks, "get_store", lambda: store)
    inc_id = _awaiting(store, am_payload)
    tasks.execute_remediation.apply(args=[inc_id]).get()
    again = tasks.execute_remediation.apply(args=[inc_id]).get()
    assert again == {"skipped": "resolved"}


def test_restart_patch_matches_kubectl_rollout_restart():
    change = plan_patch(RemediationProposal(action="restart_deployment", rationale="r"))
    ann = change["body"]["spec"]["template"]["metadata"]["annotations"]
    assert "kubectl.kubernetes.io/restartedAt" in ann


def test_runbook_search_finds_oom_runbook():
    hits = get_index().search("oom killed checkout container exit code 137", k=1)
    assert hits[0][0].runbook == "oomkilled"

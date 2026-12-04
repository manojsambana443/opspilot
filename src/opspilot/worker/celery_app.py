"""Celery runs the slow, side-effecting part: executing an approved remediation.

Why Celery here and SQS for analysis: analysis is triggered by external events and must
survive bursts, so it sits behind SQS with a DLQ. Remediation is triggered by our own API
after a human clicks approve, needs retries with backoff on transient Kubernetes API
errors, and benefits from Celery's task state and acks_late behaviour.
"""

import logging

from celery import Celery

from opspilot.config import get_settings
from opspilot.deps import get_store
from opspilot.metrics import REMEDIATIONS
from opspilot.models import IncidentStatus
from opspilot.remediation.actions import RemediationError, execute
from opspilot.store import InvalidTransition

log = logging.getLogger(__name__)
settings = get_settings()

celery_app = Celery("opspilot", broker=settings.celery_broker_url, backend=settings.celery_result_backend)
celery_app.conf.update(
    task_acks_late=True,              # only ack after the task finishes, so a crash means redelivery
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_serializer="json",
    accept_content=["json"],
    task_default_queue="remediation",
)


class TransientError(Exception):
    pass


@celery_app.task(
    bind=True,
    autoretry_for=(TransientError,),
    retry_backoff=True,          # 1s, 2s, 4s ...
    retry_backoff_max=60,
    retry_jitter=True,
    max_retries=4,
    name="opspilot.execute_remediation",
)
def execute_remediation(self, incident_id: str) -> dict:
    store = get_store()
    inc = store.get(incident_id)
    if inc is None:
        return {"skipped": "not found"}
    # Idempotent: a redelivered task for an already finished incident is a no-op.
    if inc.status in (IncidentStatus.RESOLVED, IncidentStatus.FAILED, IncidentStatus.REJECTED):
        return {"skipped": inc.status.value}
    if inc.status is IncidentStatus.APPROVED:
        try:
            store.transition(incident_id, IncidentStatus.EXECUTING, note=f"celery task {self.request.id}")
        except InvalidTransition:
            return {"skipped": "another worker took it"}
    assert inc.proposal is not None
    try:
        result = execute(inc.proposal, inc.alert.namespace, dry_run=settings.remediation_dry_run)
    except RemediationError as exc:
        # Permanent: retrying won't help.
        REMEDIATIONS.labels(inc.proposal.action, "failed").inc()
        store.transition(incident_id, IncidentStatus.FAILED, note=str(exc), error=str(exc))
        return {"failed": str(exc)}
    except Exception as exc:
        # Kubernetes API hiccup, network blip: retry with backoff.
        REMEDIATIONS.labels(inc.proposal.action, "retry").inc()
        if self.request.retries >= self.max_retries:
            store.transition(incident_id, IncidentStatus.FAILED, note="retries exhausted", error=str(exc))
            return {"failed": str(exc)}
        raise TransientError(str(exc)) from exc
    REMEDIATIONS.labels(inc.proposal.action, "dry_run" if result["dry_run"] else "applied").inc()
    store.transition(incident_id, IncidentStatus.RESOLVED, note="remediation executed", remediation_result=result)
    return result

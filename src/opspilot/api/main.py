import logging
import secrets
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response, status
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel

from opspilot.config import Settings, get_settings
from opspilot.deps import get_queue, get_store
from opspilot.logsetup import setup_logging
from opspilot.metrics import ALERTS_RECEIVED, MESSAGES_PUBLISHED
from opspilot.models import Alert, AlertmanagerPayload, Incident, IncidentStatus
from opspilot.queue import IncidentQueue
from opspilot.store import IncidentStore, InvalidTransition

log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    setup_logging(get_settings().log_level)
    yield


app = FastAPI(title="OpsPilot", version="0.3.0", lifespan=lifespan)

StoreDep = Annotated[IncidentStore, Depends(get_store)]
QueueDep = Annotated[IncidentQueue, Depends(get_queue)]
SettingsDep = Annotated[Settings, Depends(get_settings)]


def require_api_key(settings: SettingsDep, x_api_key: Annotated[str | None, Header()] = None) -> None:
    if not x_api_key or not secrets.compare_digest(x_api_key, settings.api_key):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid api key")


class IngestResult(BaseModel):
    incident_id: str
    created: bool
    published: bool


class IngestResponse(BaseModel):
    accepted: int
    skipped_resolved: int
    incidents: list[IngestResult]


class Decision(BaseModel):
    approver: str
    comment: str = ""


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok"}


@app.get("/readyz")
def readyz(store: StoreDep, queue: QueueDep) -> dict:
    try:
        store.col.database.client.admin.command("ping")
        depth = queue.depth()
    except Exception as exc:
        raise HTTPException(503, f"dependency not ready: {exc}") from exc
    return {"status": "ready", "queue_depth": depth}


@app.get("/metrics")
def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/v1/alerts/alertmanager", status_code=status.HTTP_202_ACCEPTED, response_model=IngestResponse)
def ingest_alertmanager(payload: AlertmanagerPayload, store: StoreDep, queue: QueueDep) -> IngestResponse:
    """Alertmanager webhook. Each firing alert becomes one incident and one SQS message.

    Outbox style write: the incident is saved with published=False first, then sent to SQS,
    then marked published. If the process dies between those steps the worker's outbox relay
    publishes it later, so an alert is never silently lost.
    """
    results: list[IngestResult] = []
    skipped = 0
    for am in payload.alerts:
        if am.status != "firing":
            skipped += 1
            ALERTS_RECEIVED.labels("resolved_ignored").inc()
            continue
        alert = Alert.from_alertmanager(am)
        incident = Incident(id=Incident.make_id(alert.dedup_key), dedup_key=alert.dedup_key, alert=alert)
        saved, created = store.create_if_absent(incident)
        published = saved.published
        if created or not saved.published:
            try:
                queue.publish("analyze", {"incident_id": saved.id})
                store.mark_published(saved.id)
                MESSAGES_PUBLISHED.labels("api").inc()
                published = True
            except Exception:
                # Saved but not published. The outbox relay will pick it up.
                log.exception("sqs publish failed, left for outbox relay", extra={"ctx": {"incident_id": saved.id}})
        ALERTS_RECEIVED.labels("new" if created else "duplicate").inc()
        results.append(IngestResult(incident_id=saved.id, created=created, published=published))
    return IngestResponse(accepted=len(results), skipped_resolved=skipped, incidents=results)


@app.get("/v1/incidents", response_model=list[Incident])
def list_incidents(store: StoreDep, status_: Annotated[IncidentStatus | None, Query(alias="status")] = None,
                   limit: int = 50) -> list[Incident]:
    return store.find(status_, min(limit, 200))


@app.get("/v1/incidents/{incident_id}", response_model=Incident)
def get_incident(incident_id: str, store: StoreDep) -> Incident:
    inc = store.get(incident_id)
    if inc is None:
        raise HTTPException(404, "incident not found")
    return inc


@app.post("/v1/incidents/{incident_id}/approve", dependencies=[Depends(require_api_key)])
def approve(incident_id: str, decision: Decision, store: StoreDep) -> dict:
    from opspilot.worker.celery_app import execute_remediation

    try:
        inc = store.transition(incident_id, IncidentStatus.APPROVED,
                               note=f"approved by {decision.approver}: {decision.comment}")
    except KeyError as exc:
        raise HTTPException(404, "incident not found") from exc
    except InvalidTransition as exc:
        raise HTTPException(409, f"cannot approve: {exc}") from exc
    task = execute_remediation.delay(inc.id)
    return {"incident_id": inc.id, "status": inc.status, "task_id": task.id}


@app.post("/v1/incidents/{incident_id}/reject", dependencies=[Depends(require_api_key)])
def reject(incident_id: str, decision: Decision, store: StoreDep) -> dict:
    try:
        inc = store.transition(incident_id, IncidentStatus.REJECTED,
                               note=f"rejected by {decision.approver}: {decision.comment}")
    except KeyError as exc:
        raise HTTPException(404, "incident not found") from exc
    except InvalidTransition as exc:
        raise HTTPException(409, f"cannot reject: {exc}") from exc
    return {"incident_id": inc.id, "status": inc.status}


@app.post("/v1/admin/dlq/redrive", dependencies=[Depends(require_api_key)])
def redrive(queue: QueueDep, store: StoreDep, limit: int = 100) -> dict:
    """Replay DLQ messages after the cause has been fixed. The worker re-queues the FAILED
    incident when the replayed message arrives."""
    return {"moved": queue.redrive_dlq(limit)}


@app.get("/v1/admin/queue", dependencies=[Depends(require_api_key)])
def queue_depth(queue: QueueDep) -> dict:
    return queue.depth()

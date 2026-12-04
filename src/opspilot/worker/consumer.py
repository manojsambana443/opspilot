"""SQS consumer that runs the agent workflow for each incident.

Delivery semantics, step by step:
  1. long-poll SQS for a batch
  2. claim the incident id in Redis (idempotency). Duplicates are deleted, in-flight ones skipped
  3. move the incident to ANALYZING and run the LangGraph workflow
  4. save findings + proposal, move to AWAITING_APPROVAL, mark the claim done, delete the message
  5. on any exception: release the claim and leave the message. SQS makes it visible again after
     the visibility timeout. After maxReceiveCount attempts SQS moves it to the DLQ.

It also runs the outbox relay: incidents that were saved by the API but never published
(API crashed between the Mongo insert and the SQS send) get published here.
"""

import logging
import signal
import time

from prometheus_client import start_http_server

from opspilot.agents.graph import build_graph
from opspilot.config import Settings, get_settings
from opspilot.deps import get_queue, get_redis, get_store
from opspilot.idempotency import ClaimResult, IdempotencyGuard
from opspilot.llm.gateway import LLMGateway
from opspilot.logsetup import setup_logging
from opspilot.metrics import INCIDENT_SECONDS, MESSAGES_PUBLISHED, WORKER_MESSAGES
from opspilot.models import IncidentStatus
from opspilot.queue import IncidentQueue, QueueMessage
from opspilot.store import IncidentStore, InvalidTransition
from opspilot.tools.k8s import build_reader

log = logging.getLogger(__name__)


class IncidentWorker:
    def __init__(self, settings: Settings, queue: IncidentQueue, store: IncidentStore,
                 guard: IdempotencyGuard, graph):
        self.settings = settings
        self.queue = queue
        self.store = store
        self.guard = guard
        self.graph = graph
        self._running = True
        self._last_relay = 0.0

    def stop(self, *_):
        log.info("shutdown requested, finishing current batch")
        self._running = False

    def run_forever(self) -> None:
        while self._running:
            self.relay_outbox()
            for msg in self.queue.receive():
                self.handle(msg)

    # ------------------------------------------------------------------

    def handle(self, msg: QueueMessage) -> str:
        kind = msg.body.get("kind")
        incident_id = msg.body.get("incident_id")
        ctx = {"incident_id": incident_id, "message_id": msg.message_id, "receive_count": msg.receive_count}
        if kind != "analyze" or not incident_id:
            log.error("unknown message, deleting", extra={"ctx": ctx})
            self.queue.delete(msg.receipt_handle)
            WORKER_MESSAGES.labels("dropped").inc()
            return "dropped"

        claim = self.guard.claim(f"analyze:{incident_id}")
        if claim is ClaimResult.ALREADY_DONE:
            self.queue.delete(msg.receipt_handle)
            WORKER_MESSAGES.labels("duplicate").inc()
            log.info("duplicate message, already processed", extra={"ctx": ctx})
            return "duplicate"
        if claim is ClaimResult.IN_PROGRESS:
            # Another worker has it. Leave the message; if that worker dies, the claim TTL and
            # the SQS visibility timeout both expire and the message comes back.
            WORKER_MESSAGES.labels("in_progress_elsewhere").inc()
            return "in_progress"

        try:
            self.process(incident_id, ctx)
        except Exception:
            log.exception("processing failed, message will be retried", extra={"ctx": ctx})
            self.guard.release(f"analyze:{incident_id}")
            self._mark_failed_if_last_attempt(incident_id, msg.receive_count)
            WORKER_MESSAGES.labels("error").inc()
            return "error"

        self.guard.complete(f"analyze:{incident_id}")
        self.queue.delete(msg.receipt_handle)
        WORKER_MESSAGES.labels("ok").inc()
        return "ok"

    def process(self, incident_id: str, ctx: dict) -> None:
        inc = self.store.get(incident_id)
        if inc is None:
            raise LookupError(f"incident {incident_id} not found")
        if inc.status is IncidentStatus.FAILED and inc.category is None:
            # replayed from the DLQ after a fix
            inc = self.store.transition(incident_id, IncidentStatus.QUEUED, note="replayed from DLQ")
        if inc.status not in (IncidentStatus.QUEUED, IncidentStatus.ANALYZING):
            log.info("incident already past analysis, nothing to do", extra={"ctx": ctx})
            return
        if inc.status is IncidentStatus.QUEUED:
            self.store.transition(incident_id, IncidentStatus.ANALYZING, note="worker picked up")
        self.store.increment_attempts(incident_id)

        start = time.perf_counter()
        result = self.graph.invoke({"incident_id": incident_id, "alert": inc.alert, "findings": [],
                                    "providers_used": [], "usage": {}})
        elapsed = time.perf_counter() - start
        INCIDENT_SECONDS.observe(elapsed)

        cls = result["classification"]
        self.store.transition(
            incident_id,
            IncidentStatus.AWAITING_APPROVAL,
            note=f"analysis done in {elapsed:.2f}s via {', '.join(result.get('providers_used', []))}",
            category=cls.category.value,
            findings=[f.model_dump() for f in result.get("findings", [])],
            proposal=result["proposal"].model_dump(),
            guardrail_note=result.get("guardrail_note"),
            llm_usage=result.get("usage", {}),
        )
        log.info("incident analysed", extra={"ctx": {**ctx, "category": cls.category.value,
                                                     "action": result["proposal"].action,
                                                     "seconds": round(elapsed, 3)}})

    def _mark_failed_if_last_attempt(self, incident_id: str, receive_count: int) -> None:
        # Matches maxReceiveCount on the queue. The message itself goes to the DLQ via SQS.
        if receive_count >= 3:
            try:
                self.store.transition(incident_id, IncidentStatus.FAILED, note="moved to DLQ after 3 attempts")
            except (InvalidTransition, KeyError):
                pass

    def relay_outbox(self) -> int:
        now = time.monotonic()
        if now - self._last_relay < 15:
            return 0
        self._last_relay = now
        n = 0
        for inc in self.store.unpublished_older_than(self.settings.outbox_relay_after_seconds):
            self.queue.publish("analyze", {"incident_id": inc.id})
            self.store.mark_published(inc.id)
            MESSAGES_PUBLISHED.labels("outbox_relay").inc()
            n += 1
        if n:
            log.warning("outbox relay published stuck incidents", extra={"ctx": {"count": n}})
        return n


def main() -> None:
    s = get_settings()
    setup_logging(s.log_level)
    start_http_server(s.worker_metrics_port)
    graph = build_graph(LLMGateway.from_settings(s), build_reader(s.k8s_mode))
    worker = IncidentWorker(
        s, get_queue(), get_store(),
        IdempotencyGuard(get_redis(), s.sqs_visibility_timeout, s.idempotency_ttl_seconds),
        graph,
    )
    signal.signal(signal.SIGTERM, worker.stop)
    signal.signal(signal.SIGINT, worker.stop)
    log.info("worker started", extra={"ctx": {"queue": s.sqs_queue_name}})
    worker.run_forever()


if __name__ == "__main__":
    main()

"""MongoDB persistence for incidents. Each incident keeps its full execution history so a
run can be audited step by step."""

from datetime import UTC, datetime, timedelta
from typing import Any

from pymongo import ASCENDING, MongoClient, ReturnDocument
from pymongo.collection import Collection
from pymongo.errors import DuplicateKeyError

from opspilot.models import Incident, IncidentStatus

# Allowed status transitions. Anything else is rejected, which protects against
# out-of-order or duplicate messages moving an incident backwards.
TRANSITIONS: dict[IncidentStatus, set[IncidentStatus]] = {
    IncidentStatus.QUEUED: {IncidentStatus.ANALYZING, IncidentStatus.FAILED},
    IncidentStatus.ANALYZING: {IncidentStatus.AWAITING_APPROVAL, IncidentStatus.FAILED, IncidentStatus.QUEUED},
    IncidentStatus.AWAITING_APPROVAL: {IncidentStatus.APPROVED, IncidentStatus.REJECTED},
    IncidentStatus.APPROVED: {IncidentStatus.EXECUTING},
    IncidentStatus.EXECUTING: {IncidentStatus.RESOLVED, IncidentStatus.FAILED, IncidentStatus.APPROVED},
    IncidentStatus.FAILED: {IncidentStatus.QUEUED},
    IncidentStatus.REJECTED: set(),
    IncidentStatus.RESOLVED: set(),
}


class InvalidTransition(Exception):
    pass


class IncidentStore:
    def __init__(self, client: MongoClient, db: str):
        self.col: Collection = client[db]["incidents"]

    def ensure_indexes(self) -> None:
        self.col.create_index([("dedup_key", ASCENDING)], unique=True)
        self.col.create_index([("status", ASCENDING), ("updated_at", ASCENDING)])
        self.col.create_index([("published", ASCENDING), ("created_at", ASCENDING)])

    # ---- create / read ----

    def create_if_absent(self, incident: Incident) -> tuple[Incident, bool]:
        """Insert the incident unless one with the same dedup_key exists.
        Returns (incident, created)."""
        doc = incident.model_dump(mode="python")
        doc["_id"] = incident.id
        try:
            self.col.insert_one(doc)
            return incident, True
        except DuplicateKeyError:
            existing = self.col.find_one({"dedup_key": incident.dedup_key})
            return self._to_model(existing), False

    def get(self, incident_id: str) -> Incident | None:
        doc = self.col.find_one({"_id": incident_id})
        return self._to_model(doc) if doc else None

    def find(self, status: IncidentStatus | None = None, limit: int = 50) -> list[Incident]:
        q: dict[str, Any] = {"status": status.value} if status else {}
        return [self._to_model(d) for d in self.col.find(q).sort("created_at", -1).limit(limit)]

    # ---- outbox ----

    def mark_published(self, incident_id: str) -> None:
        self.col.update_one({"_id": incident_id}, {"$set": {"published": True}})

    def unpublished_older_than(self, seconds: int) -> list[Incident]:
        cutoff = datetime.now(UTC) - timedelta(seconds=seconds)
        return [self._to_model(d) for d in self.col.find({"published": False, "created_at": {"$lt": cutoff}})]

    # ---- state changes ----

    def transition(self, incident_id: str, to: IncidentStatus, note: str = "", **fields: Any) -> Incident:
        current = self.get(incident_id)
        if current is None:
            raise KeyError(incident_id)
        if to not in TRANSITIONS[current.status]:
            raise InvalidTransition(f"{current.status} -> {to}")
        now = datetime.now(UTC)
        update: dict[str, Any] = {"$set": {"status": to.value, "updated_at": now, **fields}}
        update["$push"] = {"history": {"at": now, "from": current.status.value, "to": to.value, "note": note}}
        # Conditional update on the current status guards against two writers racing.
        doc = self.col.find_one_and_update(
            {"_id": incident_id, "status": current.status.value},
            update,
            return_document=ReturnDocument.AFTER,
        )
        if doc is None:
            raise InvalidTransition(f"{incident_id} changed concurrently")
        return self._to_model(doc)

    def update_fields(self, incident_id: str, **fields: Any) -> None:
        fields["updated_at"] = datetime.now(UTC)
        self.col.update_one({"_id": incident_id}, {"$set": fields})

    def increment_attempts(self, incident_id: str) -> None:
        self.col.update_one({"_id": incident_id}, {"$inc": {"attempts": 1}})

    @staticmethod
    def _to_model(doc: dict[str, Any]) -> Incident:
        doc = dict(doc)
        doc.pop("_id", None)
        for k in ("created_at", "updated_at"):
            if isinstance(doc.get(k), datetime) and doc[k].tzinfo is None:
                doc[k] = doc[k].replace(tzinfo=UTC)
        return Incident.model_validate(doc)

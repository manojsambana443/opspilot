import hashlib
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class IncidentStatus(StrEnum):
    QUEUED = "queued"
    ANALYZING = "analyzing"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXECUTING = "executing"
    RESOLVED = "resolved"
    FAILED = "failed"


class Category(StrEnum):
    CRASHLOOP = "crashloop"
    OOM = "oom_killed"
    DB_CONNECTION = "db_connection"
    HIGH_LATENCY = "high_latency"
    DISK_PRESSURE = "disk_pressure"
    BAD_DEPLOY = "bad_deploy"
    UNKNOWN = "unknown"


# ---------- Alertmanager webhook (subset of fields we use) ----------

class AMAlert(BaseModel):
    status: str = "firing"
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    startsAt: str | None = None
    fingerprint: str | None = None


class AlertmanagerPayload(BaseModel):
    version: str = "4"
    status: str = "firing"
    receiver: str = "opspilot"
    alerts: list[AMAlert]


# ---------- Internal models ----------

class Alert(BaseModel):
    name: str
    severity: str = "warning"
    namespace: str = "default"
    service: str | None = None
    pod: str | None = None
    summary: str = ""
    description: str = ""
    logs: str | None = None
    starts_at: str | None = None
    fingerprint: str

    @classmethod
    def from_alertmanager(cls, a: AMAlert) -> "Alert":
        labels, ann = a.labels, a.annotations
        name = labels.get("alertname", "UnknownAlert")
        fp = a.fingerprint or hashlib.sha256(
            "|".join(f"{k}={v}" for k, v in sorted(labels.items())).encode()
        ).hexdigest()[:16]
        return cls(
            name=name,
            severity=labels.get("severity", "warning"),
            namespace=labels.get("namespace", "default"),
            service=labels.get("service") or labels.get("deployment") or labels.get("app"),
            pod=labels.get("pod"),
            summary=ann.get("summary", ""),
            description=ann.get("description", ""),
            logs=ann.get("logs"),
            starts_at=a.startsAt,
            fingerprint=fp,
        )

    @property
    def dedup_key(self) -> str:
        """Same alert firing again (same fingerprint and start time) must not create a second incident."""
        return f"{self.fingerprint}:{self.starts_at or 'na'}"


class Finding(BaseModel):
    agent: str
    summary: str
    evidence: list[str] = Field(default_factory=list)
    data: dict[str, Any] = Field(default_factory=dict)


class Classification(BaseModel):
    category: Category
    confidence: float = Field(ge=0.0, le=1.0)
    reason: str


class RemediationProposal(BaseModel):
    action: str
    target: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    rationale: str
    risk: str = "low"


class Incident(BaseModel):
    id: str
    dedup_key: str
    alert: Alert
    status: IncidentStatus = IncidentStatus.QUEUED
    category: Category | None = None
    findings: list[Finding] = Field(default_factory=list)
    proposal: RemediationProposal | None = None
    guardrail_note: str | None = None
    remediation_result: dict[str, Any] | None = None
    published: bool = False
    attempts: int = 0
    llm_usage: dict[str, int] = Field(default_factory=dict)
    history: list[dict[str, Any]] = Field(default_factory=list)
    error: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @staticmethod
    def make_id(dedup_key: str) -> str:
        return "inc_" + hashlib.sha256(dedup_key.encode()).hexdigest()[:12]

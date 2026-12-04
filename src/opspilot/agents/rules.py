"""Deterministic fallbacks used when no LLM provider is available.

These are intentionally simple keyword rules. They keep the pipeline producing a sane
answer during an LLM outage, and they give CI a reproducible baseline for the eval set.
"""

import re

from opspilot.models import Alert, Category, Classification, Finding, RemediationProposal

_RULES: list[tuple[Category, list[str]]] = [
    (Category.OOM, [r"oomkilled", r"out of memory", r"memory limit", r"exit code 137", r"java\.lang\.outofmemory"]),
    (Category.DB_CONNECTION, [r"connection pool", r"too many connections", r"could not connect to (server|database)",
                              r"connection refused.*(5432|3306)", r"hikari", r"remaining connection slots"]),
    (Category.DISK_PRESSURE, [r"diskpressure", r"no space left", r"disk usage", r"ephemeral.storage", r"evicted"]),
    (Category.BAD_DEPLOY, [r"after (the )?deploy", r"new (version|release|image)", r"rollout", r"imagepullbackoff",
                           r"errimagepull", r"since v\d", r"regression"]),
    (Category.HIGH_LATENCY, [r"latency", r"p9[59]", r"slow", r"timeout", r"response time"]),
    (Category.CRASHLOOP, [r"crash ?loop", r"back-off restarting", r"restart(ing|ed)? (count|loop)",
                          r"panic:", r"exited with code [1-9]"]),
]


def classify(alert: Alert, extra_text: str = "") -> Classification:
    text = " ".join([alert.name, alert.summary, alert.description, alert.logs or "", extra_text]).lower()
    best, hits = Category.UNKNOWN, 0
    for cat, patterns in _RULES:
        n = sum(1 for p in patterns if re.search(p, text))
        if n > hits:
            best, hits = cat, n
    conf = 0.0 if best is Category.UNKNOWN else min(0.5 + 0.15 * hits, 0.9)
    return Classification(category=best, confidence=conf, reason=f"rules: {hits} keyword matches")


_DEFAULT_ACTION = {
    Category.CRASHLOOP: ("restart_deployment", {}),
    Category.OOM: ("increase_memory_limit", {"memory_mi": 1024}),
    Category.DB_CONNECTION: ("scale_deployment", {"replicas": 2}),
    Category.HIGH_LATENCY: ("scale_deployment", {"replicas": 4}),
    Category.DISK_PRESSURE: ("escalate_to_oncall", {}),
    Category.BAD_DEPLOY: ("rollback_deployment", {}),
    Category.UNKNOWN: ("escalate_to_oncall", {}),
}


def propose(alert: Alert, category: Category, findings: list[Finding]) -> RemediationProposal:
    action, params = _DEFAULT_ACTION[category]
    # A crashloop that started right after a rollout is a bad deploy, not a flaky pod.
    if category is Category.CRASHLOOP and any("rollout" in f.summary.lower() or "new image" in f.summary.lower()
                                               for f in findings):
        action, params = "rollback_deployment", {}
    return RemediationProposal(
        action=action,
        target=alert.service,
        params=params,
        rationale=f"rules: default action for {category.value}",
        risk="low" if action in ("restart_deployment", "escalate_to_oncall") else "medium",
    )

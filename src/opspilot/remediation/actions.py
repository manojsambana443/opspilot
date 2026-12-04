"""Executes an approved remediation. Only runs from the Celery task, never from an agent.

Dry run is the default. In dry run the exact change is logged and recorded on the
incident but nothing is sent to the cluster. Live mode needs a ServiceAccount with patch
rights on deployments in the target namespace, which is a separate, narrower role from
the read-only one the agents use.
"""

import logging
from datetime import UTC, datetime
from typing import Any

from opspilot.models import RemediationProposal

log = logging.getLogger(__name__)


class RemediationError(Exception):
    pass


def plan_patch(p: RemediationProposal) -> dict[str, Any]:
    """Translate an action into the Kubernetes change it would make."""
    if p.action == "restart_deployment":
        # Same thing `kubectl rollout restart` does.
        return {"kind": "patch", "body": {"spec": {"template": {"metadata": {"annotations": {
            "kubectl.kubernetes.io/restartedAt": datetime.now(UTC).isoformat()}}}}}}
    if p.action == "scale_deployment":
        return {"kind": "scale", "body": {"spec": {"replicas": p.params["replicas"]}}}
    if p.action == "increase_memory_limit":
        return {"kind": "patch_container_memory", "memory": f"{p.params['memory_mi']}Mi"}
    if p.action == "rollback_deployment":
        return {"kind": "rollback"}
    if p.action == "escalate_to_oncall":
        return {"kind": "notify"}
    raise RemediationError(f"unknown action {p.action}")


def execute(p: RemediationProposal, namespace: str, dry_run: bool = True) -> dict[str, Any]:
    change = plan_patch(p)
    record = {"action": p.action, "target": p.target, "namespace": namespace,
              "change": change, "dry_run": dry_run}
    if dry_run or change["kind"] == "notify":
        log.info("remediation (dry run)" if dry_run else "escalation", extra={"ctx": record})
        return record
    if not p.target:
        raise RemediationError("no target deployment")

    from kubernetes import client, config

    config.load_incluster_config()
    apps = client.AppsV1Api()
    if change["kind"] == "patch":
        apps.patch_namespaced_deployment(p.target, namespace, change["body"])
    elif change["kind"] == "scale":
        apps.patch_namespaced_deployment_scale(p.target, namespace, change["body"])
    elif change["kind"] == "patch_container_memory":
        dep = apps.read_namespaced_deployment(p.target, namespace)
        name = dep.spec.template.spec.containers[0].name
        apps.patch_namespaced_deployment(p.target, namespace, {"spec": {"template": {"spec": {"containers": [
            {"name": name, "resources": {"limits": {"memory": change["memory"]}}}]}}}})
    elif change["kind"] == "rollback":
        # Roll back to the previous ReplicaSet's pod template.
        rs_list = apps.list_namespaced_replica_set(namespace, label_selector=f"app={p.target}").items
        rs_list.sort(key=lambda r: int(r.metadata.annotations.get("deployment.kubernetes.io/revision", 0)))
        if len(rs_list) < 2:
            raise RemediationError("no previous revision to roll back to")
        prev = rs_list[-2].spec.template
        prev.metadata.labels.pop("pod-template-hash", None)
        apps.patch_namespaced_deployment(p.target, namespace, {"spec": {"template": prev}})
    log.info("remediation applied", extra={"ctx": record})
    return record

"""Read-only Kubernetes access for the diagnostics agent.

In the cluster the worker runs with a ServiceAccount bound to a read-only Role
(get/list on pods, events, deployments, pods/log). The agent can't change anything here;
changes only happen in the remediation task after a human approves.

`fixture` mode serves canned cluster state from fixtures/ so the whole pipeline can be
run and tested on a laptop without a cluster.
"""

import json
import logging
from pathlib import Path
from typing import Any, Protocol

log = logging.getLogger(__name__)
FIXTURES = Path(__file__).resolve().parents[3] / "fixtures" / "k8s"


class K8sReader(Protocol):
    def pod_status(self, namespace: str, pod: str | None, service: str | None) -> dict[str, Any]: ...
    def recent_events(self, namespace: str, name_hint: str | None, limit: int = 15) -> list[str]: ...
    def pod_logs(self, namespace: str, pod: str | None, tail: int = 200) -> str: ...


class FixtureK8sReader:
    def __init__(self, root: Path = FIXTURES):
        self.root = root

    def _load(self, namespace: str, hint: str | None) -> dict[str, Any]:
        # pod names look like <deployment>-<replicaset hash>-<pod hash>
        base = hint.rsplit("-", 2)[0] if hint and hint.count("-") >= 2 else None
        for name in filter(None, [hint, base, "default"]):
            f = self.root / f"{namespace}__{name}.json"
            if f.exists():
                return json.loads(f.read_text())
        f = self.root / "default.json"
        return json.loads(f.read_text()) if f.exists() else {}

    def pod_status(self, namespace, pod, service):
        return self._load(namespace, service or pod).get("pod_status", {})

    def recent_events(self, namespace, name_hint, limit=15):
        return self._load(namespace, name_hint).get("events", [])[:limit]

    def pod_logs(self, namespace, pod, tail=200):
        return "\n".join(self._load(namespace, pod).get("logs", [])[-tail:])


class LiveK8sReader:
    def __init__(self, mode: str):
        from kubernetes import client, config

        config.load_incluster_config() if mode == "incluster" else config.load_kube_config()
        self.core = client.CoreV1Api()

    def _pick_pod(self, namespace: str, pod: str | None, service: str | None):
        if pod:
            return self.core.read_namespaced_pod(pod, namespace)
        selector = f"app={service}" if service else None
        pods = self.core.list_namespaced_pod(namespace, label_selector=selector, limit=20).items
        # most restarted pod is usually the interesting one
        pods.sort(key=lambda p: sum(cs.restart_count for cs in (p.status.container_statuses or [])), reverse=True)
        return pods[0] if pods else None

    def pod_status(self, namespace, pod, service):
        p = self._pick_pod(namespace, pod, service)
        if p is None:
            return {}
        containers = []
        for cs in p.status.container_statuses or []:
            waiting = cs.state.waiting.reason if cs.state and cs.state.waiting else None
            last = cs.last_state.terminated.reason if cs.last_state and cs.last_state.terminated else None
            containers.append({"name": cs.name, "ready": cs.ready, "restarts": cs.restart_count,
                               "waiting_reason": waiting, "last_terminated_reason": last})
        return {"pod": p.metadata.name, "phase": p.status.phase, "containers": containers}

    def recent_events(self, namespace, name_hint, limit=15):
        evs = self.core.list_namespaced_event(namespace, limit=200).items
        if name_hint:
            evs = [e for e in evs if name_hint in (e.involved_object.name or "")]
        evs.sort(key=lambda e: e.last_timestamp or e.event_time or 0, reverse=True)
        return [f"{e.type} {e.reason}: {e.message}" for e in evs[:limit]]

    def pod_logs(self, namespace, pod, tail=200):
        if not pod:
            return ""
        try:
            return self.core.read_namespaced_pod_log(pod, namespace, tail_lines=tail, previous=True)
        except Exception:
            return self.core.read_namespaced_pod_log(pod, namespace, tail_lines=tail)


def build_reader(mode: str) -> K8sReader:
    if mode == "fixture":
        return FixtureK8sReader()
    return LiveK8sReader(mode)

from opspilot.llm.gateway import LLMGateway
from opspilot.models import Alert, AMAlert


class FakeProvider:
    def __init__(self, name, replies):
        self.name = name
        self.replies = list(replies)
        self.calls = 0

    def chat(self, system, user):
        self.calls += 1
        r = self.replies.pop(0) if self.replies else self.replies_default
        if isinstance(r, Exception):
            raise r
        return r, {"input_tokens": 100, "output_tokens": 20}

    replies_default = "{}"


def _alert(**labels) -> Alert:
    base = {"alertname": "KubePodCrashLooping", "namespace": "payments", "service": "payments-api"}
    base.update(labels)
    return Alert.from_alertmanager(AMAlert(labels=base, annotations={"summary": "crash looping"}))


def test_graph_runs_specialists_in_parallel_and_proposes(graph):
    out = graph.invoke({"incident_id": "t1", "alert": _alert(), "findings": [], "providers_used": [], "usage": {}})
    assert out["classification"].category.value == "crashloop"
    assert {f.agent for f in out["findings"]} == {"log_analyst", "k8s_diagnostics", "runbook_agent"}
    k8s = next(f for f in out["findings"] if f.agent == "k8s_diagnostics")
    assert k8s.data["restarts"] == 14
    # crash started after a rollout of a new image, so rollback is the right call
    assert out["proposal"].action == "rollback_deployment"


def test_router_uses_llm_when_available():
    from opspilot.agents.graph import build_graph
    from opspilot.tools.k8s import FixtureK8sReader

    llm_router = '{"category": "oom_killed", "confidence": 0.8, "reason": "exit 137"}'
    finding = '{"agent": "x", "summary": "heap exhausted", "evidence": []}'
    proposal = '{"action": "increase_memory_limit", "params": {"memory_mi": 2048}, "rationale": "oom"}'
    p = FakeProvider("fake", [llm_router, finding, proposal])
    g = build_graph(LLMGateway([p]), FixtureK8sReader())
    out = g.invoke({"incident_id": "t2", "alert": _alert(alertname="Whatever"), "findings": [],
                    "providers_used": [], "usage": {}})
    assert out["classification"].category.value == "oom_killed"
    assert out["proposal"].params == {"memory_mi": 2048}
    assert out["usage"]["input_tokens"] == 300
    assert "router:fake" in out["providers_used"]


def test_model_cannot_propose_actions_outside_allowlist():
    from opspilot.agents.graph import build_graph
    from opspilot.tools.k8s import FixtureK8sReader

    bad = '{"action": "delete_namespace", "rationale": "clean slate"}'
    router = '{"category": "crashloop", "confidence": 0.9, "reason": "r"}'
    finding = '{"agent": "log_analyst", "summary": "s"}'
    g = build_graph(LLMGateway([FakeProvider("fake", [router, finding, bad])]), FixtureK8sReader())
    out = g.invoke({"incident_id": "t3", "alert": _alert(), "findings": [], "providers_used": [], "usage": {}})
    assert out["proposal"].action == "escalate_to_oncall"
    assert "allowlist" in out["guardrail_note"]

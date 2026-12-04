"""The multi-agent workflow, built with LangGraph.

    START
      |
    router            classifies the incident and decides which specialists to run
      |  (fan-out, specialists run in parallel)
      +--> log_analyst       reads sanitized logs, summarizes the failure
      +--> k8s_diagnostics   read-only pod status and events
      +--> runbook_agent     retrieves matching runbook sections
      |  (fan-in)
    remediation       proposes one allowlisted action, then stops for human approval
      |
     END

Specialists append to `findings` through a list reducer, which is what lets them run in
the same step without overwriting each other.
"""

import logging
import operator
import time
from collections.abc import Callable
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph

from opspilot.agents import rules
from opspilot.guardrails import UNTRUSTED_NOTICE, safe_proposal, sanitize_untrusted, wrap_untrusted
from opspilot.llm.gateway import LLMGateway
from opspilot.metrics import AGENT_NODE_SECONDS
from opspilot.models import Alert, Category, Classification, Finding, RemediationProposal
from opspilot.rag.runbooks import BM25Index, get_index
from opspilot.tools.k8s import K8sReader

log = logging.getLogger(__name__)


def _merge_usage(a: dict[str, int], b: dict[str, int]) -> dict[str, int]:
    return {k: a.get(k, 0) + b.get(k, 0) for k in set(a) | set(b)}


class AgentState(TypedDict, total=False):
    incident_id: str
    alert: Alert
    classification: Classification
    plan: list[str]
    findings: Annotated[list[Finding], operator.add]
    proposal: RemediationProposal
    guardrail_note: str | None
    providers_used: Annotated[list[str], operator.add]
    usage: Annotated[dict[str, int], _merge_usage]


SPECIALISTS = ("log_analyst", "k8s_diagnostics", "runbook_agent")

# Which specialists are worth running for each category. Every category gets the runbook
# agent; logs are skipped for disk pressure where node events matter more.
PLAN_BY_CATEGORY: dict[Category, list[str]] = {
    Category.CRASHLOOP: ["log_analyst", "k8s_diagnostics", "runbook_agent"],
    Category.OOM: ["k8s_diagnostics", "log_analyst", "runbook_agent"],
    Category.DB_CONNECTION: ["log_analyst", "runbook_agent"],
    Category.HIGH_LATENCY: ["log_analyst", "k8s_diagnostics", "runbook_agent"],
    Category.DISK_PRESSURE: ["k8s_diagnostics", "runbook_agent"],
    Category.BAD_DEPLOY: ["k8s_diagnostics", "log_analyst", "runbook_agent"],
    Category.UNKNOWN: ["log_analyst", "k8s_diagnostics", "runbook_agent"],
}


def timed(name: str, fn: Callable[[AgentState], dict[str, Any]]) -> Callable[[AgentState], dict[str, Any]]:
    def wrapper(state: AgentState) -> dict[str, Any]:
        start = time.perf_counter()
        try:
            return fn(state)
        finally:
            AGENT_NODE_SECONDS.labels(name).observe(time.perf_counter() - start)
    return wrapper


def _alert_brief(a: Alert) -> str:
    return (f"alert={a.name} severity={a.severity} namespace={a.namespace} service={a.service} "
            f"pod={a.pod}\nsummary: {a.summary}\ndescription: {a.description}")


def build_graph(llm: LLMGateway, k8s: K8sReader, index: BM25Index | None = None):
    index = index or get_index()

    # ---------------- router ----------------
    def router(state: AgentState) -> dict[str, Any]:
        alert = state["alert"]
        logs, _ = sanitize_untrusted(alert.logs, max_chars=2000)
        res = llm.structured(
            system=(
                "You are an SRE triage agent. Classify the incident into exactly one category: "
                + ", ".join(c.value for c in Category) + ". " + UNTRUSTED_NOTICE
            ),
            user=_alert_brief(alert) + "\n" + wrap_untrusted(logs),
            schema=Classification,
            fallback=lambda: rules.classify(alert),
        )
        cls: Classification = res.value  # type: ignore[assignment]
        return {
            "classification": cls,
            "plan": PLAN_BY_CATEGORY[cls.category],
            "providers_used": [f"router:{res.provider}"],
            "usage": res.usage,
        }

    def route(state: AgentState) -> list[str]:
        return state["plan"]

    # ---------------- specialists ----------------
    def log_analyst(state: AgentState) -> dict[str, Any]:
        alert = state["alert"]
        raw = alert.logs or k8s.pod_logs(alert.namespace, alert.pod)
        clean, redacted = sanitize_untrusted(raw)
        if not clean:
            return {"findings": [Finding(agent="log_analyst", summary="no logs available")]}

        def fallback() -> Finding:
            markers = ("error", "fatal", "panic", "exception", "killed", "refused")
            interesting = [ln for ln in clean.splitlines() if any(w in ln.lower() for w in markers)]
            return Finding(agent="log_analyst",
                           summary=(interesting[0][:200] if interesting else "no error lines found"),
                           evidence=interesting[-5:])

        res = llm.structured(
            system=("You analyse application logs for an incident. Summarise the root failure in one or two "
                    "sentences and quote up to 5 evidence lines. Set agent to 'log_analyst'. " + UNTRUSTED_NOTICE),
            user=_alert_brief(alert) + "\n" + wrap_untrusted(clean),
            schema=Finding,
            fallback=fallback,
        )
        finding: Finding = res.value  # type: ignore[assignment]
        finding.agent = "log_analyst"
        finding.data["redacted_lines"] = redacted
        return {"findings": [finding], "providers_used": [f"log_analyst:{res.provider}"], "usage": res.usage}

    def k8s_diagnostics(state: AgentState) -> dict[str, Any]:
        # Pure tool call, no LLM needed: the structured data is passed on to remediation.
        alert = state["alert"]
        status = k8s.pod_status(alert.namespace, alert.pod, alert.service)
        events = k8s.recent_events(alert.namespace, alert.service or alert.pod)
        restarts = sum(c.get("restarts", 0) for c in status.get("containers", []))
        reasons = sorted({r for c in status.get("containers", [])
                          for r in (c.get("waiting_reason"), c.get("last_terminated_reason")) if r})
        rollout = [e for e in events if any(k in e for k in ("ScalingReplicaSet", "Pulled", "rollout"))]
        summary = f"pod {status.get('pod', '?')} phase={status.get('phase', '?')} restarts={restarts}"
        if reasons:
            summary += f" reasons={','.join(reasons)}"
        if rollout:
            summary += " recent rollout detected (new image)"
        return {"findings": [Finding(agent="k8s_diagnostics", summary=summary, evidence=events[:5],
                                     data={"status": status, "restarts": restarts, "reasons": reasons})]}

    def runbook_agent(state: AgentState) -> dict[str, Any]:
        alert, cls = state["alert"], state["classification"]
        query = f"{cls.category.value.replace('_', ' ')} {alert.name} {alert.summary}"
        hits = index.search(query, k=2)
        if not hits:
            return {"findings": [Finding(agent="runbook_agent", summary="no matching runbook")]}
        best = hits[0][0].runbook
        # Hand the remediation agent the "what to do" part of the best runbook, whichever
        # section of it matched the query.
        steps = [c.text for c in index.chunks if c.runbook == best and c.title.endswith("Remediation")]
        return {"findings": [Finding(
            agent="runbook_agent",
            summary=f"{hits[0][0].title.split(' / ')[0]} (runbooks/{best}.md)",
            evidence=(steps or [hits[0][0].text])[:1] + [h[0].text[:600] for h in hits],
            data={"runbooks": [h[0].runbook for h in hits], "scores": [round(h[1], 2) for h in hits]},
        )]}

    # ---------------- remediation ----------------
    def remediation(state: AgentState) -> dict[str, Any]:
        alert, cls, findings = state["alert"], state["classification"], state.get("findings", [])
        findings_txt = "\n".join(f"- [{f.agent}] {f.summary}" for f in findings)
        runbook_txt = "\n\n".join(e for f in findings if f.agent == "runbook_agent" for e in f.evidence)
        res = llm.structured(
            system=(
                "You are the remediation agent. Propose exactly ONE action from this list: "
                "restart_deployment, rollback_deployment, scale_deployment (params.replicas 1-10), "
                "increase_memory_limit (params.memory_mi 256-4096), escalate_to_oncall. "
                "Prefer the least risky action that the evidence supports. If unsure, escalate."
            ),
            user=(f"{_alert_brief(alert)}\ncategory: {cls.category.value}\n\nfindings:\n{findings_txt}\n\n"
                  f"runbook guidance:\n{runbook_txt[:3000]}"),
            schema=RemediationProposal,
            fallback=lambda: rules.propose(alert, cls.category, findings),
        )
        proposal, note = safe_proposal(res.value)  # type: ignore[arg-type]
        if proposal.target is None:
            proposal.target = alert.service
        return {"proposal": proposal, "guardrail_note": note,
                "providers_used": [f"remediation:{res.provider}"], "usage": res.usage}

    g = StateGraph(AgentState)
    g.add_node("router", timed("router", router))
    g.add_node("log_analyst", timed("log_analyst", log_analyst))
    g.add_node("k8s_diagnostics", timed("k8s_diagnostics", k8s_diagnostics))
    g.add_node("runbook_agent", timed("runbook_agent", runbook_agent))
    g.add_node("remediation", timed("remediation", remediation))

    g.add_edge(START, "router")
    g.add_conditional_edges("router", route, list(SPECIALISTS))
    for s in SPECIALISTS:
        g.add_edge(s, "remediation")
    g.add_edge("remediation", END)
    return g.compile()

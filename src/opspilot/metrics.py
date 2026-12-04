from prometheus_client import Counter, Histogram

ALERTS_RECEIVED = Counter("opspilot_alerts_received_total", "Alerts received by the webhook", ["result"])
MESSAGES_PUBLISHED = Counter("opspilot_messages_published_total", "Messages published to SQS", ["source"])
WORKER_MESSAGES = Counter("opspilot_worker_messages_total", "Messages handled by the worker", ["result"])
AGENT_NODE_SECONDS = Histogram(
    "opspilot_agent_node_seconds", "Time spent in each agent node", ["node"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30),
)
INCIDENT_SECONDS = Histogram(
    "opspilot_incident_analysis_seconds", "End to end analysis time per incident",
    buckets=(0.5, 1, 2, 5, 10, 20, 40, 60, 120),
)
LLM_CALLS = Counter("opspilot_llm_calls_total", "LLM calls by provider and outcome", ["provider", "outcome"])
LLM_TOKENS = Counter("opspilot_llm_tokens_total", "Tokens used by provider", ["provider", "kind"])
REMEDIATIONS = Counter("opspilot_remediations_total", "Remediation executions", ["action", "result"])

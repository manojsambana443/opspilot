# High latency (p95 / p99 above SLO)

## Symptoms
p95 or p99 response time above the SLO for more than 5 minutes. Upstream timeouts, slow responses, growing request queue.

## Diagnosis
1. Check whether traffic increased (requests per second) or latency rose at constant traffic.
2. Check CPU throttling and pod saturation. If pods are CPU bound, scaling out helps.
3. Check downstream dependencies (database, external APIs) in the traces.

## Remediation
- If pods are saturated because of more traffic, scale the deployment out (and check the HPA max).
- If a downstream dependency is slow, escalate to its owner, scaling this service will not help.

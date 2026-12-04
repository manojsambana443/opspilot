# Container OOMKilled

## Symptoms
Container terminated with reason OOMKilled, exit code 137. Memory usage hits the container limit right before the restart.

## Diagnosis
1. `kubectl describe pod <pod>` shows Last State Terminated, Reason OOMKilled.
2. Compare memory usage in Grafana against the limit in the deployment spec.
3. Check for a memory leak: steady growth over hours points to a leak, a sudden spike points to a large request or batch job.

## Remediation
- Short term: increase the memory limit of the deployment (stay within the node size, max 4Gi without review).
- Long term: profile the application. Raising limits for a real leak only delays the next OOM.

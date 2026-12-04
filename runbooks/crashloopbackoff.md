# Pod in CrashLoopBackOff

## Symptoms
Pod status shows CrashLoopBackOff, restart count keeps rising, readiness probe never passes. Alert KubePodCrashLooping fires.

## Diagnosis
1. `kubectl describe pod <pod>` and check Last State, exit code and events.
2. `kubectl logs <pod> --previous` to read the logs of the crashed container.
3. Exit code 1 usually means an application error on startup (bad config, missing env var, failed dependency).
4. Check whether the crash started right after a rollout (`kubectl rollout history deploy/<name>`).

## Remediation
- If the crash started right after a new image was rolled out, roll back the deployment.
- If it is a transient dependency failure at startup and the dependency is healthy again, restart the deployment.
- If a config or secret is missing, escalate to the owning team, a restart will not help.

# Bad deployment, roll back

## Symptoms
Error rate or crash loops start within minutes of a rollout. ImagePullBackOff or ErrImagePull for a new tag. Regression reported since a specific version.

## Diagnosis
1. `kubectl rollout history deploy/<name>` and compare the revision time with the alert start.
2. Diff the new and previous pod template (image tag, env vars, config maps).
3. Check the CI pipeline for the release that went out.

## Remediation
- Roll back the deployment to the previous revision (`kubectl rollout undo deploy/<name>`).
- Freeze further deploys of the service until the regression is understood.

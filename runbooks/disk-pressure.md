# Node DiskPressure / no space left on device

## Symptoms
Node condition DiskPressure is true, pods get evicted, writes fail with "no space left on device". Ephemeral storage usage is high.

## Diagnosis
1. `kubectl describe node <node>` and check Conditions and Allocated resources.
2. Find large container logs or images: `crictl images`, `du -sh /var/log/pods/*`.
3. Check for pods writing large files to emptyDir without a sizeLimit.

## Remediation
- Escalate to the platform on-call: cleaning a node or replacing it needs node access.
- Add ephemeral-storage limits and emptyDir sizeLimit to the offending workload.

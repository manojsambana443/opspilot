# Database connection pool exhaustion

## Symptoms
Errors like "remaining connection slots are reserved", "too many connections", HikariPool connection timeout, or "could not connect to server". Requests fail or time out while CPU stays low.

## Diagnosis
1. Check active connections on the database (`SELECT count(*) FROM pg_stat_activity;`).
2. Compare against max_connections and the per-pod pool size times the replica count.
3. Look for long running or idle-in-transaction sessions holding connections.

## Remediation
- If replicas times pool size exceeds max_connections, scale the deployment down to a safe replica count.
- Kill idle-in-transaction sessions older than 10 minutes after confirming with the owner.
- Long term: add PgBouncer or RDS Proxy in front of the database.

"""Redis based idempotency guard for the worker.

SQS is at-least-once, so the same message can arrive twice (retries, visibility timeout
expiry, a crashed worker). Before running agents we claim the incident id in Redis:

  claim()    SET key "processing" NX EX <visibility timeout>
  complete() SET key "done" EX <ttl>
  release()  DEL key   (on failure, so the SQS retry can process it again)

If the key is "processing" another worker owns it right now. If it is "done" the
message is a duplicate and can be deleted safely.
"""

from enum import StrEnum

from redis import Redis


class ClaimResult(StrEnum):
    CLAIMED = "claimed"
    IN_PROGRESS = "in_progress"
    ALREADY_DONE = "already_done"


class IdempotencyGuard:
    def __init__(self, redis: Redis, processing_ttl: int, done_ttl: int, prefix: str = "opspilot:idem"):
        self.redis = redis
        self.processing_ttl = processing_ttl
        self.done_ttl = done_ttl
        self.prefix = prefix

    def _key(self, op_id: str) -> str:
        return f"{self.prefix}:{op_id}"

    def claim(self, op_id: str) -> ClaimResult:
        key = self._key(op_id)
        if self.redis.set(key, "processing", nx=True, ex=self.processing_ttl):
            return ClaimResult.CLAIMED
        current = self.redis.get(key)
        if current in (b"done", "done"):
            return ClaimResult.ALREADY_DONE
        return ClaimResult.IN_PROGRESS

    def complete(self, op_id: str) -> None:
        self.redis.set(self._key(op_id), "done", ex=self.done_ttl)

    def release(self, op_id: str) -> None:
        self.redis.delete(self._key(op_id))

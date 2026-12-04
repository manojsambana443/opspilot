import threading
import time


class CircuitBreaker:
    """Classic three state breaker.

    closed     normal, calls go through
    open       provider failed `threshold` times in a row, calls are skipped for `reset_seconds`
    half_open  after the cool down one trial call is allowed; success closes, failure reopens
    """

    def __init__(self, threshold: int = 3, reset_seconds: float = 60.0, clock=time.monotonic):
        self.threshold = threshold
        self.reset_seconds = reset_seconds
        self.clock = clock
        self.failures = 0
        self.opened_at: float | None = None
        self._lock = threading.Lock()

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        if self.clock() - self.opened_at >= self.reset_seconds:
            return "half_open"
        return "open"

    def allow(self) -> bool:
        return self.state != "open"

    def record_success(self) -> None:
        with self._lock:
            self.failures = 0
            self.opened_at = None

    def record_failure(self) -> None:
        with self._lock:
            self.failures += 1
            if self.failures >= self.threshold or self.state == "half_open":
                self.opened_at = self.clock()

"""Token-bucket rate limiter, one bucket per API key.

In-memory and single-process on purpose: it keeps the first version simple.
With more than one gateway instance, the buckets would need to live in a shared
store such as Redis, otherwise each instance would hand out its own allowance.
"""
import time
from dataclasses import dataclass, field


@dataclass
class Bucket:
    rate: float  # tokens added per second
    burst: float  # bucket capacity
    tokens: float = field(init=False)
    updated: float = field(default_factory=time.monotonic)

    def __post_init__(self) -> None:
        self.tokens = self.burst

    def take(self, now: float | None = None) -> tuple[bool, float]:
        """Try to take one token. Returns (allowed, seconds_until_next_token)."""
        now = time.monotonic() if now is None else now
        self.tokens = min(self.burst, self.tokens + (now - self.updated) * self.rate)
        self.updated = now
        if self.tokens >= 1:
            self.tokens -= 1
            return True, 0.0
        return False, (1 - self.tokens) / self.rate


class RateLimiter:
    def __init__(self) -> None:
        self._buckets: dict[str, Bucket] = {}

    def check(self, key: str, rate: float, burst: float) -> tuple[bool, float]:
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = self._buckets[key] = Bucket(rate=rate, burst=burst)
        return bucket.take()

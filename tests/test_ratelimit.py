import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from ratelimit import Bucket, RateLimiter  # noqa: E402


def test_burst_then_reject():
    bucket = Bucket(rate=1.0, burst=3.0)
    now = bucket.updated
    assert [bucket.take(now)[0] for _ in range(3)] == [True, True, True]
    allowed, retry_after = bucket.take(now)
    assert allowed is False
    assert 0 < retry_after <= 1.0


def test_refills_over_time():
    bucket = Bucket(rate=2.0, burst=2.0)
    now = bucket.updated
    bucket.take(now)
    bucket.take(now)
    assert bucket.take(now)[0] is False
    # half a second at 2 tokens/second refills one token
    assert bucket.take(now + 0.5)[0] is True


def test_never_exceeds_burst():
    bucket = Bucket(rate=100.0, burst=2.0)
    now = bucket.updated + 60
    assert bucket.take(now)[0] is True
    assert bucket.tokens <= 1.0


def test_keys_are_independent():
    limiter = RateLimiter()
    for _ in range(5):
        limiter.check("a", rate=0.001, burst=5)
    assert limiter.check("a", rate=0.001, burst=5)[0] is False
    assert limiter.check("b", rate=0.001, burst=5)[0] is True

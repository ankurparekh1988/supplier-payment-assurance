"""Step-up rate limiting: per verified subject, a global cap, and a bounded key set."""

from uuid import UUID, uuid4

import pytest

from spa.app.errors import RateLimitedError
from spa.app.rate_limit import StepUpLimiter

A = (UUID(int=1), UUID(int=2))
B = (UUID(int=1), UUID(int=3))


def _limiter(clock: list[float], **overrides: float) -> StepUpLimiter:
    settings = {"burst": 3.0, "per_second": 1.0, "global_burst": 100.0, "global_per_second": 100.0}
    return StepUpLimiter(**(settings | overrides), clock=lambda: clock[0])  # type: ignore[arg-type]


def test_a_burst_beyond_the_bucket_is_refused() -> None:
    clock = [0.0]
    limiter = _limiter(clock)
    for _ in range(3):
        limiter.take(A)
    with pytest.raises(RateLimitedError):
        limiter.take(A)


def test_the_bucket_refills_with_time() -> None:
    clock = [0.0]
    limiter = _limiter(clock)
    for _ in range(3):
        limiter.take(A)
    clock[0] += 1.0
    limiter.take(A)
    with pytest.raises(RateLimitedError):
        limiter.take(A)


def test_subjects_are_independent() -> None:
    clock = [0.0]
    limiter = _limiter(clock)
    for _ in range(3):
        limiter.take(A)
    limiter.take(B)


def test_the_global_cap_holds_across_subjects() -> None:
    clock = [0.0]
    limiter = _limiter(clock, global_burst=4.0, global_per_second=0.0)
    for _ in range(4):
        limiter.take((uuid4(), uuid4()))
    with pytest.raises(RateLimitedError):
        limiter.take((uuid4(), uuid4()))


def test_a_refused_request_spends_nothing() -> None:
    clock = [0.0]
    limiter = _limiter(clock, global_burst=4.0, global_per_second=0.0)
    for _ in range(3):
        limiter.take(A)
    with pytest.raises(RateLimitedError):
        limiter.take(A)  # A's own bucket is empty: the global bucket keeps its token
    limiter.take(B)


def test_the_key_set_is_bounded_and_evicts_the_least_recent() -> None:
    clock = [0.0]
    limiter = _limiter(clock, burst=1.0, per_second=0.0)
    limiter.max_keys = 2
    limiter.take(A)
    limiter.take(B)
    limiter.take((uuid4(), uuid4()))  # evicts A, the least recently used
    assert len(limiter) == 2
    limiter.take(A)  # a fresh bucket: the bound costs accuracy, never memory


def test_the_default_bound_is_ten_thousand_keys() -> None:
    assert StepUpLimiter().max_keys == 10_000

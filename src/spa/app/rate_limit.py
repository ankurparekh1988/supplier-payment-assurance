"""Rate limiting for step-up, keyed on the verified token's subject.

Two token buckets must both have a token: the subject's own (directory id and object id,
taken from the verified access token, never from a header) and a global one across
everyone. A refused request spends nothing. At most ``max_keys`` subjects are tracked;
beyond that the least recently seen is forgotten, which can only give it a fresh
bucket, so memory stays bounded.

State is in process memory: it resets when the API restarts, and two revisions running
side by side each keep their own. That is a stated limitation, not a defence against a
distributed flood; the global cap bounds what one replica accepts.
"""

import time
from collections import OrderedDict
from collections.abc import Callable
from uuid import UUID

from spa.app.errors import RateLimitedError

Subject = tuple[UUID, UUID]
"""(directory id, object id) from a verified access token."""


class _Bucket:
    __slots__ = ("tokens", "updated")

    def __init__(self, tokens: float, now: float) -> None:
        self.tokens = tokens
        self.updated = now

    def refill(self, now: float, burst: float, per_second: float) -> None:
        self.tokens = min(burst, self.tokens + (now - self.updated) * per_second)
        self.updated = now


class StepUpLimiter:
    """Per-subject and global token buckets for the step-up routes."""

    def __init__(
        self,
        *,
        burst: float = 5.0,
        per_second: float = 0.2,
        global_burst: float = 60.0,
        global_per_second: float = 2.0,
        max_keys: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Set the limits.

        Args:
            burst (float): A subject's bucket size: requests it may make at once.
            per_second (float): A subject's refill rate (0.2: one every five seconds).
            global_burst (float): The global bucket size.
            global_per_second (float): The global refill rate.
            max_keys (int): Subjects tracked at most.
            clock (Callable[[], float]): Monotonic seconds; tests inject one.
        """
        self._burst = burst
        self._rate = per_second
        self._global_burst = global_burst
        self._global_rate = global_per_second
        self.max_keys = max_keys
        self._clock = clock
        self._global = _Bucket(global_burst, clock())
        self._subjects: OrderedDict[Subject, _Bucket] = OrderedDict()

    def __len__(self) -> int:
        """How many subjects are tracked.

        Returns:
            int: The count.
        """
        return len(self._subjects)

    def take(self, subject: Subject) -> None:
        """Spend one token from the subject's bucket and the global one, or neither.

        Args:
            subject (Subject): The verified caller.

        Raises:
            RateLimitedError: If either bucket is empty.
        """
        now = self._clock()
        bucket = self._subjects.pop(subject, None) or _Bucket(self._burst, now)
        self._subjects[subject] = bucket  # most recently used last
        while len(self._subjects) > self.max_keys:
            self._subjects.popitem(last=False)
        bucket.refill(now, self._burst, self._rate)
        self._global.refill(now, self._global_burst, self._global_rate)
        if bucket.tokens < 1 or self._global.tokens < 1:
            raise RateLimitedError("step-up rate limit")
        bucket.tokens -= 1
        self._global.tokens -= 1

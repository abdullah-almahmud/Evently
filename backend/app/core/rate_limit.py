import time
from collections import defaultdict, deque
from typing import Deque, Dict
from fastapi import HTTPException, status


class FailureLimiter:
    """
    Blocks a key (e.g. a login email) after too many recent failures.
    shortcut: per-process memory, so each worker counts separately; move to Redis if scaled out.
    """

    _MAX_KEYS = 10_000

    def __init__(self, max_failures: int = 10, window_seconds: int = 900) -> None:
        self.max_failures = max_failures
        self.window = window_seconds
        self._failures: Dict[str, Deque[float]] = defaultdict(deque)

    def _prune(self, key: str, now: float) -> Deque[float]:
        hits = self._failures[key]
        while hits and now - hits[0] > self.window:
            hits.popleft()
        return hits

    def check(self, key: str) -> None:
        now = time.monotonic()
        hits = self._prune(key, now)
        if not hits:
            self._failures.pop(key, None)
            return
        if len(hits) >= self.max_failures:
            retry_after = max(1, int(self.window - (now - hits[0])))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many failed attempts. Please try again later.",
                headers={"Retry-After": str(retry_after)},
            )

    def fail(self, key: str) -> None:
        now = time.monotonic()
        if len(self._failures) > self._MAX_KEYS:
            for k in list(self._failures):
                if not self._prune(k, now):
                    self._failures.pop(k, None)
        self._prune(key, now).append(now)

    def reset(self, key: str) -> None:
        self._failures.pop(key, None)


login_limiter = FailureLimiter()

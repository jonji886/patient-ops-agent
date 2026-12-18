"""Dependency-free fixed-window rate limiting for the public demo surface.

Two endpoints need a guard once the Agent talks to a paid model on a public
address:

* POST /api/v1/auth/login uses a password that the README publishes, so it is
  a brute-force and abuse target;
* POST /api/v1/conversations/{id}/messages triggers one billed LLM call per
  request, so an unattended browser tab or a scripted client can spend money.

Design notes
------------
Windows are derived from time.monotonic rather than the injected business
Clock.  The local synthetic demo runs on a FixedClock whose value never
advances; a business-clock window would therefore never roll over and would
permanently lock the demo once the first window filled up.  Rate limiting is
about elapsed wall time, so it gets its own monotonic time source, which stays
injectable for deterministic tests.
"""

from dataclasses import dataclass
from threading import RLock
from time import monotonic
from typing import Callable, Dict, Mapping, Optional, Tuple

# A public endpoint must not be able to grow this map without bound.
MAX_TRACKED_KEYS = 4096


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    limit: int
    remaining: int
    retry_after_seconds: int


class RateLimitExceeded(Exception):
    """Raised when a request is over its window budget; mapped to HTTP 429."""

    def __init__(self, decision: RateLimitDecision, scope: str) -> None:
        self.decision = decision
        self.scope = scope
        super().__init__("rate limit exceeded for scope " + scope)


class FixedWindowRateLimiter:
    """Per-key fixed-window counter.

    Deliberately in-process: the Agent API runs as a single container, so the
    limit is per replica.  A multi-replica deployment needs a shared store
    (Redis or a database counter); that trade-off is documented in the README
    instead of being hidden behind an abstraction this project does not need.
    """

    def __init__(self, window_seconds: int = 60,
                 time_source: Callable[[], float] = monotonic) -> None:
        if window_seconds < 1:
            raise ValueError("window_seconds must be at least 1")
        self.window_seconds = window_seconds
        self._time = time_source
        self._lock = RLock()
        self._buckets: Dict[str, Tuple[int, int]] = {}
        self._rejected_total = 0

    def check(self, key: str, limit: int) -> RateLimitDecision:
        """Consume one unit for key; a limit of 0 or less disables the guard."""

        if limit <= 0:
            return RateLimitDecision(True, limit, limit, 0)
        now = self._time()
        window = int(now // self.window_seconds)
        with self._lock:
            current = self._buckets.get(key)
            if current is None or current[0] != window:
                if len(self._buckets) >= MAX_TRACKED_KEYS:
                    self._evict(window)
                count = 0
            else:
                count = current[1]
            if count >= limit:
                self._rejected_total += 1
                retry_after = int((window + 1) * self.window_seconds - now)
                return RateLimitDecision(False, limit, 0, max(retry_after, 1))
            self._buckets[key] = (window, count + 1)
            return RateLimitDecision(True, limit, max(limit - count - 1, 0), 0)

    def snapshot(self) -> Dict[str, int]:
        with self._lock:
            return {"tracked_keys": len(self._buckets), "rejected_total": self._rejected_total}

    def _evict(self, window: int) -> None:
        """Drop stale windows; halve the map if every key is still current."""

        for key in [k for k, (seen, _) in self._buckets.items() if seen != window]:
            self._buckets.pop(key, None)
        if len(self._buckets) >= MAX_TRACKED_KEYS:
            for key in list(self._buckets)[: MAX_TRACKED_KEYS // 2]:
                self._buckets.pop(key, None)


def client_ip(headers: Mapping[str, str], remote_host: Optional[str]) -> str:
    """Return the peer address as seen by this process.

    The right-most X-Forwarded-For entry is used, not the left-most: a client
    may prepend arbitrary values to that header, while the nginx proxy in front
    of this service appends the real peer address last
    ($proxy_add_x_forwarded_for).  With exactly one trusted proxy the
    right-most entry is the only one a direct client cannot forge.
    """

    forwarded = None
    for name, value in headers.items():
        # Case-insensitive on purpose: HTTP header names are, and this must not
        # depend on the Mapping implementation the caller passes in.
        if name.lower() == "x-forwarded-for":
            forwarded = value
            break
    if forwarded:
        parts = [part.strip() for part in forwarded.split(",") if part.strip()]
        if parts:
            return parts[-1]
    return remote_host or "unknown"

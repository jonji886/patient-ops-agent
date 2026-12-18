"""Fixed-window guard behaviour, including the wall-clock source it must use."""

import pytest

from patient_ops_agent.ratelimit import MAX_TRACKED_KEYS, FixedWindowRateLimiter, client_ip


class FakeTime:
    """Injectable monotonic source so window boundaries stay deterministic."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_allows_requests_up_to_the_limit_within_one_window():
    limiter = FixedWindowRateLimiter(window_seconds=60, time_source=FakeTime())

    decisions = [limiter.check("login:203.0.113.7", 3) for _ in range(3)]

    assert [item.allowed for item in decisions] == [True, True, True]
    assert [item.remaining for item in decisions] == [2, 1, 0]


def test_rejects_once_the_budget_is_spent_and_reports_retry_after():
    limiter = FixedWindowRateLimiter(window_seconds=60, time_source=FakeTime(1000.0))
    for _ in range(2):
        assert limiter.check("message:ACTOR-P1001", 2).allowed

    blocked = limiter.check("message:ACTOR-P1001", 2)

    assert not blocked.allowed
    assert blocked.remaining == 0
    # window 16 covers [960, 1020), so the budget returns 20 seconds later
    assert blocked.retry_after_seconds == 20
    assert limiter.snapshot()["rejected_total"] == 1


def test_window_rollover_restores_the_budget():
    fake = FakeTime(1000.0)
    limiter = FixedWindowRateLimiter(window_seconds=60, time_source=fake)
    assert limiter.check("key", 1).allowed
    assert not limiter.check("key", 1).allowed

    fake.advance(61)

    assert limiter.check("key", 1).allowed


def test_keys_are_isolated_so_one_actor_cannot_lock_out_another():
    limiter = FixedWindowRateLimiter(window_seconds=60, time_source=FakeTime())
    assert limiter.check("message:ACTOR-P1001", 1).allowed
    assert not limiter.check("message:ACTOR-P1001", 1).allowed

    assert limiter.check("message:ACTOR-P1002", 1).allowed


def test_non_positive_limit_disables_the_guard():
    limiter = FixedWindowRateLimiter(time_source=FakeTime())

    assert all(limiter.check("key", 0).allowed for _ in range(50))


def test_a_key_flood_cannot_grow_the_bucket_map_without_bound():
    fake = FakeTime()
    limiter = FixedWindowRateLimiter(window_seconds=60, time_source=fake)

    for index in range(MAX_TRACKED_KEYS + 25):
        limiter.check(f"login:10.0.{index // 250}.{index % 250}", 5)
        # every key lands in its own window, so all of them are stale next time
        fake.advance(61)

    assert limiter.snapshot()["tracked_keys"] <= MAX_TRACKED_KEYS


def test_a_window_smaller_than_one_second_is_rejected():
    with pytest.raises(ValueError):
        FixedWindowRateLimiter(window_seconds=0)


def test_client_ip_uses_the_right_most_forwarded_entry_the_proxy_appended():
    headers = {"x-forwarded-for": "1.1.1.1, 2.2.2.2, 203.0.113.7"}

    assert client_ip(headers, "172.22.0.3") == "203.0.113.7"


def test_client_ip_ignores_a_spoofed_left_most_entry():
    # A client sent "8.8.8.8"; nginx appended the real peer behind it, so the
    # forged prefix must not become the rate-limit key.
    headers = {"X-Forwarded-For": "8.8.8.8, 203.0.113.9"}

    assert client_ip(headers, "172.22.0.3") == "203.0.113.9"


def test_client_ip_falls_back_to_the_socket_peer():
    assert client_ip({}, "172.22.0.3") == "172.22.0.3"
    assert client_ip({}, None) == "unknown"

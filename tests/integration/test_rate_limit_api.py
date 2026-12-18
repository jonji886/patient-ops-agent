"""HTTP 429 behaviour of the public-surface guard.

These tests wire the limiter the way the composition root does, with limits low
enough to reach the boundary in a few requests.
"""

from datetime import datetime

import httpx
import pytest
import pytest_asyncio

from patient_ops_agent.api import create_agent_app
from patient_ops_agent.clock import FixedClock
from patient_ops_agent.domain import InMemoryStore
from patient_ops_agent.gateways import ClinicCoreGateway, PatientOpsGateway
from patient_ops_agent.llm import ResilientUnderstandingProvider, RuleBasedUnderstandingProvider
from patient_ops_agent.mocks import (ClinicCoreData, PatientOpsData, create_clinic_core_app,
                                     create_patient_ops_app)
from patient_ops_agent.policy import PolicyEngine
from patient_ops_agent.models import Intent, ProposedAction, UnderstandingResult
from patient_ops_agent.ratelimit import FixedWindowRateLimiter
from patient_ops_agent.security import ActorContext, issue_actor_token
from patient_ops_agent.workflow import AgentWorkflow

DEMO_PASSWORD = "123456"


@pytest_asyncio.fixture
async def limited():
    clock = FixedClock(datetime.fromisoformat("2026-08-14T09:00:00+08:00"))
    store = InMemoryStore()
    clinic_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_clinic_core_app(ClinicCoreData())),
        base_url="http://clinic-core")
    patient_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_patient_ops_app(PatientOpsData())),
        base_url="http://patient-ops")
    workflow = AgentWorkflow(store, PatientOpsGateway(patient_client), ClinicCoreGateway(clinic_client),
                             RuleBasedUnderstandingProvider(clock), PolicyEngine(), clock)
    limiter = FixedWindowRateLimiter()
    app = create_agent_app(workflow, store, clock, "test-secret", rate_limiter=limiter,
                           rate_limits={"login_per_minute": 3, "message_per_minute": 2})
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agent")
    try:
        yield client, limiter, app
    finally:
        await client.aclose()
        await clinic_client.aclose()
        await patient_client.aclose()


async def login(client, username="patient", headers=None):
    return await client.post("/api/v1/auth/login", json={"username": username, "password": DEMO_PASSWORD},
                             headers=headers or {})


@pytest.mark.asyncio
async def test_login_is_throttled_per_client_after_the_published_password_is_abused(limited):
    client, _, _ = limited

    statuses = [(await login(client)).status_code for _ in range(4)]

    assert statuses == [200, 200, 200, 429]


@pytest.mark.asyncio
async def test_a_throttled_request_uses_the_project_error_envelope_and_is_retryable(limited):
    client, _, _ = limited
    for _ in range(3):
        await login(client)

    blocked = await login(client)

    assert blocked.status_code == 429
    assert blocked.headers["Retry-After"].isdigit()
    error = blocked.json()["error"]
    assert error["code"] == "RATE_LIMITED"
    assert error["retryable"] is True
    assert error["outcome"] == "NOT_EXECUTED"
    assert error["scope"] == "login_per_minute"
    assert error["retry_after_seconds"] == int(blocked.headers["Retry-After"])
    assert DEMO_PASSWORD not in blocked.text


@pytest.mark.asyncio
async def test_the_throttle_key_is_the_proxy_peer_not_a_spoofed_header(limited):
    client, _, _ = limited
    forged = {"X-Forwarded-For": "8.8.8.8, 203.0.113.7"}
    for _ in range(3):
        assert (await login(client, headers=forged)).status_code == 200
    assert (await login(client, headers=forged)).status_code == 429

    # a different real peer is unaffected by the first client exhausting its budget
    other = {"X-Forwarded-For": "8.8.8.8, 198.51.100.4"}
    assert (await login(client, headers=other)).status_code == 200


@pytest.mark.asyncio
async def test_the_message_budget_is_per_actor_and_an_idempotent_replay_is_free(limited):
    client, _, _ = limited
    token = (await login(client)).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    conversation = (await client.post("/api/v1/conversations", json={"channel": "web_simulator"},
                                      headers={**headers, "X-Request-ID": "conv-rl-1"})).json()["conversation_id"]

    def send(request_id):
        return client.post(f"/api/v1/conversations/{conversation}/messages",
                           json={"message": "我想预约明天下午洗牙"},
                           headers={**headers, "X-Request-ID": request_id})

    assert (await send("msg-rl-1")).status_code == 202
    assert (await send("msg-rl-2")).status_code == 202
    blocked = await send("msg-rl-3")
    assert blocked.status_code == 429
    assert blocked.json()["error"]["scope"] == "message_per_minute"

    # replaying the first request ID is served from the command-result cache and
    # never reaches the model, so it must not be throttled
    replay = await send("msg-rl-1")
    assert replay.status_code == 202
    assert replay.json()["run_id"] == (await send("msg-rl-1")).json()["run_id"]


def admin_headers() -> dict:
    """Sign an admin token directly; the login throttle must not gate observability."""

    actor = ActorContext(actor_id="admin", role="ADMIN", verification_level="CHANNEL_AUTHENTICATED",
                         verified_at=datetime.fromisoformat("2026-08-14T09:00:00+08:00"))
    return {"Authorization": "Bearer " + issue_actor_token(actor, "test-secret")}


class SilentPrimary:
    model = "deepseek-flash"
    last_usage = None

    async def understand(self, request) -> UnderstandingResult:
        return UnderstandingResult(intent=Intent.UNKNOWN, confidence=0.5,
                                   proposed_action=ProposedAction.NONE)


@pytest.mark.asyncio
async def test_admin_health_metrics_expose_the_guard_counters(limited):
    client, _, _ = limited
    headers = admin_headers()

    before = (await client.get("/api/v1/admin/health-metrics", headers=headers)).json()
    assert before["rate_limit"] == {"tracked_keys": 0, "rejected_total": 0}
    # no resilient provider is wired in this fixture, so the block stays null
    # instead of pretending to report model counters
    assert before["llm"] is None

    for _ in range(4):
        await login(client)

    after = (await client.get("/api/v1/admin/health-metrics", headers=headers)).json()
    assert after["rate_limit"]["rejected_total"] == 1
    assert after["rate_limit"]["tracked_keys"] >= 1


@pytest.mark.asyncio
async def test_admin_health_metrics_report_provider_degradation_when_wired(limited):
    client, _, app = limited
    clock = FixedClock(datetime.fromisoformat("2026-08-14T09:00:00+08:00"))
    app.state.llm_provider = ResilientUnderstandingProvider(
        SilentPrimary(), RuleBasedUnderstandingProvider(clock))

    metrics = (await client.get("/api/v1/admin/health-metrics", headers=admin_headers())).json()

    assert metrics["llm"]["requests"] == 0
    assert metrics["llm"]["fallback_used"] == 0
    assert metrics["llm"]["total_tokens"] == 0

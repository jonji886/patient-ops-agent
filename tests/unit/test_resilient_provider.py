"""Degradation behaviour of the paid-model wrapper.

The workflow turns an understanding exception into a human handoff, so these
tests pin the guarantee that a transient model failure keeps the patient in the
automated flow and is reported as a fallback rather than as a model answer.
"""

import asyncio
import logging
from datetime import datetime

import httpx
import pytest
from pydantic import ValidationError

from patient_ops_agent.clock import FixedClock
from patient_ops_agent.gateways.circuit_breaker import CircuitBreaker, CircuitBreakerConfig
from patient_ops_agent.llm import ResilientUnderstandingProvider, RuleBasedUnderstandingProvider
from patient_ops_agent.llm.ports import UnderstandingRequest
from patient_ops_agent.llm.resilient import FALLBACK_MODEL_LABEL
from patient_ops_agent.models import Intent, ProposedAction, UnderstandingResult

BOOKING_MESSAGE = "我想预约明天下午洗牙"


def appointment_result() -> UnderstandingResult:
    return UnderstandingResult(intent=Intent.CREATE_APPOINTMENT, service_item_text="洗牙", confidence=0.9,
                               proposed_action=ProposedAction.SEARCH_SLOTS)


class StubPrimary:
    """Stands in for the DeepSeek adapter; raises the queued errors in order."""

    def __init__(self, result=None, errors=(), model="deepseek-flash", usage=None) -> None:
        self.result = result
        self.errors = list(errors)
        self.model = model
        self.last_usage = usage
        self.calls = 0

    async def understand(self, request: UnderstandingRequest) -> UnderstandingResult:
        self.calls += 1
        if self.errors:
            error = self.errors.pop(0)
            if error is not None:
                raise error
        return self.result


@pytest.fixture
def rule_fallback() -> RuleBasedUnderstandingProvider:
    return RuleBasedUnderstandingProvider(FixedClock(datetime.fromisoformat("2026-08-14T09:00:00+08:00")))


@pytest.mark.asyncio
async def test_a_healthy_model_answer_passes_through_unchanged(rule_fallback):
    primary = StubPrimary(result=appointment_result(), usage={"prompt_tokens": 10, "completion_tokens": 4,
                                                              "total_tokens": 14})
    provider = ResilientUnderstandingProvider(primary, rule_fallback)

    result = await provider.understand(UnderstandingRequest(message=BOOKING_MESSAGE))

    assert result.service_item_text == "洗牙"
    assert provider.degraded is False
    assert provider.model == "deepseek-flash"
    assert provider.stats["primary_successes"] == 1
    assert provider.stats["fallback_used"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    httpx.ConnectTimeout("timed out"),
    httpx.HTTPStatusError("500", request=httpx.Request("POST", "https://api.deepseek.com"),
                          response=httpx.Response(500)),
    asyncio.TimeoutError(),
    ValueError("malformed json"),
], ids=["connect-timeout", "http-500", "async-timeout", "value-error"])
async def test_a_transient_model_failure_degrades_to_the_rule_provider(rule_fallback, error):
    primary = StubPrimary(result=appointment_result(), errors=[error])
    provider = ResilientUnderstandingProvider(primary, rule_fallback)

    result = await provider.understand(UnderstandingRequest(message=BOOKING_MESSAGE))

    # The deterministic provider still understands the same sentence, so the
    # patient stays in the automated flow instead of being handed to an operator.
    assert result.intent is Intent.CREATE_APPOINTMENT
    assert provider.degraded is True
    assert provider.model == FALLBACK_MODEL_LABEL
    assert provider.stats["fallback_used"] == 1
    assert provider.stats["primary_failures"] == 1


@pytest.mark.asyncio
async def test_a_schema_invalid_model_answer_degrades_instead_of_handing_off(rule_fallback):
    invalid = None
    try:
        UnderstandingResult.model_validate({"intent": "NOT_AN_INTENT"})
    except ValidationError as exc:
        invalid = exc
    primary = StubPrimary(result=appointment_result(), errors=[invalid])
    provider = ResilientUnderstandingProvider(primary, rule_fallback)

    result = await provider.understand(UnderstandingRequest(message=BOOKING_MESSAGE))

    assert provider.degraded is True
    assert result.intent is Intent.CREATE_APPOINTMENT
    assert provider.stats["last_error"] == "ValidationError"


@pytest.mark.asyncio
async def test_an_open_circuit_stops_paying_for_calls_known_to_fail(rule_fallback):
    breaker = CircuitBreaker(default_config=CircuitBreakerConfig(failure_threshold=1, recovery_timeout_seconds=60))
    primary = StubPrimary(result=appointment_result(),
                          errors=[httpx.ConnectTimeout("first"), httpx.ConnectTimeout("second")])
    provider = ResilientUnderstandingProvider(primary, rule_fallback, breaker=breaker)

    await provider.understand(UnderstandingRequest(message=BOOKING_MESSAGE))
    second = await provider.understand(UnderstandingRequest(message=BOOKING_MESSAGE))

    assert primary.calls == 1
    assert second.intent is Intent.CREATE_APPOINTMENT
    assert provider.stats["circuit_open_skips"] == 1
    assert provider.stats["fallback_used"] == 2


@pytest.mark.asyncio
async def test_a_configured_retry_budget_is_spent_before_degrading(rule_fallback):
    primary = StubPrimary(result=appointment_result(), errors=[httpx.ConnectTimeout("first"), None])
    provider = ResilientUnderstandingProvider(primary, rule_fallback, max_attempts=2)

    result = await provider.understand(UnderstandingRequest(message=BOOKING_MESSAGE))

    assert primary.calls == 2
    assert provider.degraded is False
    assert result.service_item_text == "洗牙"
    assert provider.stats["primary_failures"] == 1
    assert provider.stats["fallback_used"] == 0


@pytest.mark.asyncio
async def test_disabling_the_fallback_preserves_the_previous_handoff_behaviour(rule_fallback):
    primary = StubPrimary(result=appointment_result(), errors=[httpx.ConnectTimeout("boom")])
    provider = ResilientUnderstandingProvider(primary, rule_fallback, fallback_enabled=False)

    with pytest.raises(httpx.HTTPError):
        await provider.understand(UnderstandingRequest(message=BOOKING_MESSAGE))


@pytest.mark.asyncio
async def test_token_usage_accumulates_so_cost_is_attributable(rule_fallback):
    usage = {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14}
    primary = StubPrimary(result=appointment_result(), usage=usage)
    provider = ResilientUnderstandingProvider(primary, rule_fallback)

    await provider.understand(UnderstandingRequest(message=BOOKING_MESSAGE))
    await provider.understand(UnderstandingRequest(message=BOOKING_MESSAGE))

    stats = provider.stats
    assert (stats["prompt_tokens"], stats["completion_tokens"], stats["total_tokens"]) == (20, 8, 28)


@pytest.mark.asyncio
async def test_degradation_is_logged_as_a_structured_warning(rule_fallback, caplog):
    primary = StubPrimary(result=appointment_result(), errors=[httpx.ConnectTimeout("boom")])
    provider = ResilientUnderstandingProvider(primary, rule_fallback)

    with caplog.at_level(logging.WARNING, logger="patient_ops_agent.llm.resilient"):
        await provider.understand(UnderstandingRequest(message=BOOKING_MESSAGE))

    assert any("llm_degraded_to_fallback" in record.getMessage() for record in caplog.records)
    # the model secret must never reach the log line
    assert all("sk-" not in record.getMessage() for record in caplog.records)


def test_a_retry_budget_below_one_is_rejected(rule_fallback):
    with pytest.raises(ValueError):
        ResilientUnderstandingProvider(StubPrimary(result=appointment_result()), rule_fallback, max_attempts=0)

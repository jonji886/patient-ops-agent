"""Primary LLM provider guarded by a deterministic fallback.

AgentWorkflow treats an understanding exception as a handoff trigger
(UNDERSTANDING_FAILED -> human operator).  With a real model behind a public
endpoint that couples two unrelated failures: a transient DeepSeek timeout
would push a patient out of the automated flow and create operator work, while
the retry budget was already spent.

This decorator keeps the patient in the automated flow by degrading to the
deterministic rule provider.  Authority never changes: the fallback result is
still only a candidate interpretation and it passes through the same Policy,
Confirmation and Tool Executor pipeline.  The degradation is recorded (trace
model label, structured log, admin health metrics) instead of being presented
as a model answer.
"""

import asyncio
import json
import logging
import time
from typing import Any, Dict, Optional, Tuple

import httpx
from pydantic import ValidationError

from patient_ops_agent.gateways.circuit_breaker import CircuitBreaker, CircuitOpenError
from patient_ops_agent.models import UnderstandingResult

from .ports import UnderstandingProvider, UnderstandingRequest

logger = logging.getLogger(__name__)

# Mirrors the exception set the workflow already treats as an understanding
# failure, so degrading here is equivalent to what would have been a handoff.
RETRYABLE_ERRORS = (
    httpx.HTTPError,
    asyncio.TimeoutError,
    ValidationError,
    ValueError,
    KeyError,
    IndexError,
    TypeError,
)

FALLBACK_MODEL_LABEL = "rule-based-fallback"


class ResilientUnderstandingProvider(UnderstandingProvider):
    """Call the paid model; on failure answer with the deterministic provider."""

    def __init__(self, primary: UnderstandingProvider, fallback: UnderstandingProvider,
                 breaker: Optional[CircuitBreaker] = None, circuit_name: str = "llm_understanding",
                 max_attempts: int = 1, fallback_enabled: bool = True) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        self.primary = primary
        self.fallback = fallback
        self.breaker = breaker
        self.circuit_name = circuit_name
        self.max_attempts = max_attempts
        self.fallback_enabled = fallback_enabled
        self._last_model: Optional[str] = getattr(primary, "model", None)
        self._last_degraded = False
        self._stats: Dict[str, Any] = {
            "requests": 0, "primary_successes": 0, "primary_failures": 0,
            "fallback_used": 0, "circuit_open_skips": 0,
            "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
            "last_duration_ms": None, "last_error": None,
        }

    @property
    def model(self) -> Optional[str]:
        """Model that answered the most recent request.

        The workflow reads this immediately after understand() returns and
        writes it into the trace, so a degraded reply is attributed to the
        fallback rather than to the paid model.  No await sits between the two
        reads, so a concurrent request cannot interleave with it.
        """

        return self._last_model

    @property
    def degraded(self) -> bool:
        return self._last_degraded

    @property
    def stats(self) -> Dict[str, Any]:
        return dict(self._stats)

    async def understand(self, request: UnderstandingRequest) -> UnderstandingResult:
        started = time.monotonic()
        self._stats["requests"] += 1
        result, error = await self._call_primary(request)
        duration_ms = round((time.monotonic() - started) * 1000, 1)
        self._stats["last_duration_ms"] = duration_ms
        if result is not None:
            self._last_degraded = False
            self._last_model = getattr(self.primary, "model", None)
            return result
        if not self.fallback_enabled:
            if isinstance(error, Exception):
                raise error
            raise RuntimeError("LLM provider failed")
        self._log_degradation(error, duration_ms)
        fallback_result = await self.fallback.understand(request)
        self._last_degraded = True
        self._last_model = getattr(self.fallback, "model", None) or FALLBACK_MODEL_LABEL
        self._stats["fallback_used"] += 1
        return fallback_result

    async def _call_primary(
        self, request: UnderstandingRequest
    ) -> Tuple[Optional[UnderstandingResult], Optional[BaseException]]:
        last_error: Optional[BaseException] = None
        for _ in range(self.max_attempts):
            try:
                if self.breaker is not None:
                    with self.breaker.guard(self.circuit_name):
                        result = await self.primary.understand(request)
                else:
                    result = await self.primary.understand(request)
            except CircuitOpenError as exc:
                # Open circuit: stop paying for calls that are known to fail.
                self._stats["circuit_open_skips"] += 1
                self._stats["last_error"] = "CIRCUIT_OPEN"
                return None, exc
            except RETRYABLE_ERRORS as exc:
                last_error = exc
                self._stats["primary_failures"] += 1
                self._stats["last_error"] = type(exc).__name__
                continue
            self._stats["primary_successes"] += 1
            self._stats["last_error"] = None
            self._absorb_usage()
            return result, None
        return None, last_error

    def _absorb_usage(self) -> None:
        """Accumulate token usage reported by the adapter, when it reports any."""

        usage = getattr(self.primary, "last_usage", None)
        if not isinstance(usage, dict):
            return
        for field in ("prompt_tokens", "completion_tokens", "total_tokens"):
            value = usage.get(field)
            if isinstance(value, int) and value > 0:
                self._stats[field] += value

    def _log_degradation(self, error: Optional[BaseException], duration_ms: float) -> None:
        logger.warning(json.dumps({
            "event": "llm_degraded_to_fallback",
            "error_type": type(error).__name__ if error else None,
            "primary_model": getattr(self.primary, "model", None),
            "duration_ms": duration_ms,
            "circuit": self.breaker.state(self.circuit_name).value if self.breaker else None,
        }, ensure_ascii=False))

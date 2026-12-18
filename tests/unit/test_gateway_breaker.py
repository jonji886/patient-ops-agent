import httpx
import pytest

from patient_ops_agent.gateways import CircuitBreaker, CircuitBreakerConfig, CircuitState, GatewayError, ClinicCoreGateway


@pytest.mark.asyncio
async def test_breaker_counts_upstream_failures_but_not_business_conflicts(monkeypatch):
    now = [100.0]
    monkeypatch.setattr('patient_ops_agent.gateways.circuit_breaker.time.monotonic', lambda: now[0])
    status = [409]
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(status[0], json={'error': {'code': 'SLOT_OCCUPIED' if status[0] == 409 else 'UPSTREAM_UNAVAILABLE',
            'message': 'test', 'retryable': status[0] != 409, 'outcome': 'NOT_EXECUTED'}})
    breaker = CircuitBreaker(default_config=CircuitBreakerConfig(failure_threshold=2, recovery_timeout_seconds=10))
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url='http://clinic') as client:
        gateway = ClinicCoreGateway(client, breaker)
        with pytest.raises(GatewayError): await gateway.create_appointment({}, 'id')
        assert breaker.state('ClinicCoreGateway') is CircuitState.CLOSED
        status[0] = 503
        for _ in range(2):
            with pytest.raises(GatewayError): await gateway.create_appointment({}, 'id')
        assert breaker.state('ClinicCoreGateway') is CircuitState.OPEN
        with pytest.raises(GatewayError) as error: await gateway.create_appointment({}, 'id')
        assert error.value.outcome == 'NOT_EXECUTED'
        assert len(calls) == 3
        now[0] += 11
        status[0] = 200
        # A successful upstream response without a valid appointment id still closes the transport breaker.
        with pytest.raises(GatewayError): await gateway.create_appointment({}, 'id')
        assert breaker.state('ClinicCoreGateway') is CircuitState.CLOSED

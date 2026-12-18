"""Validated HTTP gateways. Workflow code never builds HTTP requests."""

from typing import Any, Dict, List, Optional

import httpx

from patient_ops_agent.models import Appointment, OperationResult, Slot
from .circuit_breaker import CircuitBreaker, CircuitOpenError


class GatewayError(Exception):
    def __init__(self, code: str, message: str, retryable: bool = False, outcome: str = "NOT_EXECUTED") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.outcome = outcome


def _raise(response: httpx.Response, write: bool = False) -> None:
    if response.is_success:
        return
    try:
        detail = response.json()["error"]
        raise GatewayError(detail["code"], detail["message"], detail["retryable"], detail["outcome"])
    except (KeyError, TypeError, ValueError):
        raise GatewayError("UPSTREAM_UNAVAILABLE", f"invalid upstream response: {response.status_code}",
                           True, "UNKNOWN" if write else "NOT_EXECUTED")


class _Gateway:
    def __init__(self, client: httpx.AsyncClient, breaker: Optional[CircuitBreaker] = None) -> None:
        self.client = client
        self.breaker = breaker or CircuitBreaker()

    async def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        write = method != 'get'
        try:
            with self.breaker.guard(type(self).__name__):
                response = await getattr(self.client, method)(path, **kwargs)
                if response.status_code >= 500 or response.status_code == 429:
                    _raise(response, write=write)
                return response
        except CircuitOpenError as exc:
            raise GatewayError('UPSTREAM_UNAVAILABLE', 'upstream circuit open', False, 'NOT_EXECUTED') from exc
        except httpx.RequestError as exc:
            raise GatewayError('UPSTREAM_UNAVAILABLE', 'upstream request failed', True,
                               'UNKNOWN' if write else 'NOT_EXECUTED') from exc


class PatientOpsGateway(_Gateway):

    async def context(self, patient_id: str) -> Dict[str, Any]:
        response = await self._request('get', f"/api/v1/patients/{patient_id}/context")
        _raise(response); return response.json()

    async def consent(self, patient_id: str, channel: str) -> Dict[str, Any]:
        response = await self._request('get', f"/api/v1/patients/{patient_id}/contact-consents/{channel}")
        _raise(response); return response.json()

    async def facts(self, patient_id: str) -> List[Dict[str, Any]]:
        response = await self._request('get', f"/api/v1/patients/{patient_id}/facts")
        _raise(response); return response.json()

    async def next_best_actions(self, patient_id: str) -> List[Dict[str, Any]]:
        response = await self._request('get', f"/api/v1/patients/{patient_id}/next-best-actions")
        _raise(response); return response.json()

    async def writeback(self, payload: Dict[str, Any], key: str) -> Dict[str, Any]:
        response = await self._request('post', "/api/v1/agent-results", json=payload, headers={"Idempotency-Key": key})
        _raise(response); return response.json()


class ClinicCoreGateway(_Gateway):

    async def clinics(self) -> List[Dict[str, Any]]:
        response = await self._request('get', "/api/v1/clinics"); _raise(response); return response.json()

    async def service_items(self) -> List[Dict[str, Any]]:
        response = await self._request('get', "/api/v1/service-items"); _raise(response); return response.json()

    async def doctors(self, clinic_id: Optional[str] = None) -> List[Dict[str, Any]]:
        response = await self._request('get', "/api/v1/doctors", params={"clinic_id": clinic_id} if clinic_id else None)
        _raise(response); return response.json()

    async def search_slots(self, **params: Any) -> List[Slot]:
        response = await self._request('get', "/api/v1/slots", params={k: v for k, v in params.items() if v is not None})
        _raise(response); return [Slot.model_validate(item) for item in response.json()]

    async def patient_appointments(self, patient_id: str) -> List[Appointment]:
        response = await self._request('get', f"/api/v1/patients/{patient_id}/appointments", params={"future_only": True})
        _raise(response); return [Appointment.model_validate(item) for item in response.json()]

    async def appointment(self, appointment_id: str) -> Appointment:
        response = await self._request('get', f"/api/v1/appointments/{appointment_id}")
        _raise(response); return Appointment.model_validate(response.json())

    async def create_appointment(self, payload: Dict[str, Any], key: str) -> Dict[str, Any]:
        try:
            response = await self._request('post', "/api/v1/appointments", json=payload, headers={"Idempotency-Key": key})
        except httpx.RequestError as exc:
            raise GatewayError("UPSTREAM_UNAVAILABLE", "appointment request failed", True, "UNKNOWN") from exc
        _raise(response, write=True)
        try:
            result = response.json()
            if not isinstance(result, dict) or not result.get("appointment_id"):
                raise ValueError("missing appointment ID")
            return result
        except ValueError as exc:
            raise GatewayError("INVALID_RESPONSE", "invalid appointment response", True, "UNKNOWN") from exc

    async def cancel_appointment(self, appointment_id: str, payload: Dict[str, Any], key: str) -> Dict[str, Any]:
        try:
            response = await self._request('post', f"/api/v1/appointments/{appointment_id}/cancel", json=payload,
                                              headers={"Idempotency-Key": key})
        except httpx.RequestError as exc:
            raise GatewayError("UPSTREAM_UNAVAILABLE", "cancellation request failed", True, "UNKNOWN") from exc
        _raise(response, write=True)
        try:
            result = response.json()
            if not isinstance(result, dict) or not result.get("appointment_id"):
                raise ValueError("missing appointment ID")
            return result
        except ValueError as exc:
            raise GatewayError("INVALID_RESPONSE", "invalid cancellation response", True, "UNKNOWN") from exc

    async def operation(self, operation_id: str) -> OperationResult:
        try:
            response = await self._request('get', f"/api/v1/operations/{operation_id}")
        except httpx.RequestError as exc:
            raise GatewayError("UPSTREAM_UNAVAILABLE", "operation lookup failed", True, "UNKNOWN") from exc
        _raise(response); return OperationResult.model_validate(response.json())

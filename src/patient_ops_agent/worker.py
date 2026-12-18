"""Transactional-outbox consumer semantics for writeback and notification."""

import asyncio
import httpx
import json
import logging
from datetime import timedelta
from typing import Dict, Optional

from patient_ops_agent.clock import Clock
from patient_ops_agent.demo import FailureInjector
from patient_ops_agent.domain.models import OutboxStatus, SideEffectStatus, ManualTask
from patient_ops_agent.domain.store import InMemoryStore, StateVersionConflict
from patient_ops_agent.gateways import GatewayError, PatientOpsGateway
from patient_ops_agent.models import AgentRunStatus
from patient_ops_agent.models import ExecutionOwner, WorkflowStep
from uuid import uuid4

logger = logging.getLogger(__name__)


class NotificationSender:
    def __init__(self, failure_injector: Optional[FailureInjector] = None) -> None:
        self.messages = []
        self.fail_attempts = 0
        self.failure_injector = failure_injector

    async def send(self, payload: Dict[str, object], event_id: str) -> None:
        if self.failure_injector and self.failure_injector.consume("notification.send"):
            raise GatewayError("UPSTREAM_UNAVAILABLE", "synthetic notification failure", True)
        if self.fail_attempts > 0:
            self.fail_attempts -= 1
            raise GatewayError("UPSTREAM_UNAVAILABLE", "synthetic notification failure", True)
        if not any(item["event_id"] == event_id for item in self.messages):
            self.messages.append({"event_id": event_id, "payload": payload})


class OutboxWorker:
    def __init__(self, store: InMemoryStore, patient_ops: PatientOpsGateway, notifier: NotificationSender,
                 clock: Clock, max_attempts: int = 3, lease_seconds: int = 60, batch_size: int = 20) -> None:
        self.store = store
        self.patient_ops = patient_ops
        self.notifier = notifier
        self.clock = clock
        self.max_attempts = max_attempts
        if lease_seconds < 2 or batch_size < 1:
            raise ValueError("lease_seconds must be at least 2 and batch_size must be positive")
        self.lease_seconds = lease_seconds
        self.batch_size = batch_size

    async def process_once(self) -> int:
        processed = 0
        for _ in range(self.batch_size):
            event = self.store.claim_outbox(self.clock.now(), uuid4().hex, self.lease_seconds)
            if event is None:
                break
            event.attempt_count += 1
            try:
                if event.event_type == "WRITEBACK":
                    await asyncio.wait_for(self.patient_ops.writeback(event.payload, event.id), self.lease_seconds - 1)
                else:
                    consent = await asyncio.wait_for(self.patient_ops.consent(event.payload["patient_id"], "web_simulator"), self.lease_seconds / 2 - 0.5)
                    if type(consent.get("allowed")) is not bool:
                        raise GatewayError("INVALID_RESPONSE", "invalid consent", True)
                    if consent["allowed"]:
                        await asyncio.wait_for(self.notifier.send(event.payload, event.id), self.lease_seconds / 2 - 0.5)
                    else:
                        event.payload["notification_suppressed"] = True
                event.status = OutboxStatus.SUCCEEDED
            except (GatewayError, httpx.HTTPError, asyncio.TimeoutError, ValueError, KeyError) as exc:
                uncertain_lark_write = (event.event_type == 'WRITEBACK' and isinstance(exc, asyncio.TimeoutError)
                                        and getattr(self.patient_ops, 'timeout_requires_review', False))
                if event.attempt_count >= self.max_attempts or uncertain_lark_write or (isinstance(exc, GatewayError) and not exc.retryable):
                    event.status = OutboxStatus.FAILED_NEEDS_HUMAN
                else:
                    event.status = OutboxStatus.RETRY_SCHEDULED
                    event.next_attempt_at = self.clock.now() + timedelta(seconds=2 ** event.attempt_count)
            run = self.store.get_run(event.run_id)
            events = [event if item.id == event.id else item for item in self.store.list_outbox(event.run_id)]
            self._project(run, events)
            task = None
            if event.status is OutboxStatus.FAILED_NEEDS_HUMAN:
                if not run.manual_task_id:
                    task = ManualTask(id=f"TASK-{uuid4().hex[:12]}", run_id=run.id,
                        patient_id=run.patient_id, reason_code="SIDE_EFFECT_FAILED", created_at=self.clock.now())
                    run.manual_task_id = task.id
            try:
                self.store.complete_outbox_attempt(run, event, task)
            except StateVersionConflict:
                # The lease or projection changed. Leave recovery to a later claim.
                logger.warning(json.dumps({"event": "outbox_lease_conflict", "event_id": event.id,
                                           "run_id": event.run_id}))
                continue
            logger.info(json.dumps({"event": "outbox_attempt", "event_id": event.id, "run_id": event.run_id,
                                    "event_type": event.event_type, "attempt": event.attempt_count,
                                    "status": event.status.value}))
            processed += 1
        return processed

    def _project(self, run, events) -> None:
        for event in events:
            status = (SideEffectStatus.NOT_REQUIRED if event.payload.get("notification_suppressed")
                      else SideEffectStatus(event.status.value))
            if event.event_type == "WRITEBACK": run.writeback_status = status
            else: run.notification_status = status
        if all(event.status is OutboxStatus.SUCCEEDED for event in events):
            run.run_status = AgentRunStatus.COMPLETED
        else:
            run.run_status = AgentRunStatus.COMPLETED_WITH_PENDING_SIDE_EFFECTS


async def recover_uncertain_once(store, workflow, clock: Clock, delay_seconds: int, lease_seconds: int) -> int:
    """Recover old in-flight core operations using the same operation ID."""
    if delay_seconds < 1 or lease_seconds < 1:
        raise ValueError("recovery timing must be positive")
    recovered = 0
    now = clock.now()
    for run in store.list_runs():
        if (not run.operation_id or not run.execution_started_at or run.execution_owner is not ExecutionOwner.AGENT
                or run.workflow_step not in (WorkflowStep.EXECUTING_CORE_ACTION, WorkflowStep.RECONCILING_CORE_RESULT)
                or run.execution_started_at + timedelta(seconds=delay_seconds) > now
                or (run.recovery_lease_until and run.recovery_lease_until > now)):
            continue
        run.recovery_lease_until = now + timedelta(seconds=lease_seconds)
        try:
            store.save_run(run, expected_version=run.state_version)
        except StateVersionConflict:
            continue
        try:
            await workflow.reconcile(run.id, f"RECOVERY-{run.id}")
        except StateVersionConflict:
            logger.warning(json.dumps({"event": "recovery_conflict", "run_id": run.id}))
        except Exception as exc:
            logger.error(json.dumps({"event": "recovery_failed", "run_id": run.id,
                                     "error_type": type(exc).__name__}))
        recovered += 1
    return recovered


def run() -> None:
    from patient_ops_agent.clock import SystemClock
    from patient_ops_agent.gateways import PatientOpsGateway, ClinicCoreGateway, CircuitBreaker, CircuitBreakerConfig
    from patient_ops_agent.persistence import PostgresStore
    from patient_ops_agent.settings import Settings
    from patient_ops_agent.llm import RuleBasedUnderstandingProvider
    from patient_ops_agent.policy import PolicyEngine
    from patient_ops_agent.workflow import AgentWorkflow
    import httpx

    async def serve() -> None:
        settings = Settings()
        settings.validate_storage_configuration()
        settings.validate_lark_configuration()
        if settings.uses_sqlite:
            raise RuntimeError("SQLite local mode runs the Outbox Worker inside patient-ops-agent")
        client = httpx.AsyncClient(base_url=settings.patient_ops_base_url, timeout=5)
        clinic_client = httpx.AsyncClient(base_url=settings.clinic_core_base_url, timeout=5)
        store = PostgresStore(settings.agent_database_url)
        clock = SystemClock()
        gateway = PatientOpsGateway(client, CircuitBreaker(default_config=CircuitBreakerConfig(
            failure_threshold=settings.circuit_failure_threshold,
            recovery_timeout_seconds=settings.circuit_recovery_timeout_seconds)))
        if settings.lark_synthetic_sync_enabled:
            from patient_ops_agent.integrations.lark_base import LarkBaseWriteback, PatientOpsWithLark
            gateway = PatientOpsWithLark(gateway, LarkBaseWriteback(settings.lark_base_token, settings.lark_table_id))
        worker = OutboxWorker(store, gateway,
                              NotificationSender(), clock, settings.max_retry_attempts,
                              settings.outbox_lease_seconds, settings.outbox_batch_size)
        recovery_workflow = AgentWorkflow(store, PatientOpsGateway(client), ClinicCoreGateway(clinic_client),
                                         RuleBasedUnderstandingProvider(clock), PolicyEngine(), clock,
                                         settings.confirmation_ttl_seconds, settings.max_retry_attempts)
        try:
            while True:
                try:
                    await worker.process_once()
                    await recover_uncertain_once(store, recovery_workflow, clock,
                                                 settings.recovery_delay_seconds, settings.recovery_lease_seconds)
                except Exception as exc:
                    logger.error(json.dumps({"event": "worker_iteration_failed", "error_type": type(exc).__name__}))
                await asyncio.sleep(settings.outbox_poll_interval_seconds)
        finally:
            await client.aclose()
            await clinic_client.aclose()
            store.dispose()

    asyncio.run(serve())

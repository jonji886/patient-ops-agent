"""Composition root for SQLite local development and PostgreSQL deployment."""

import asyncio
import logging
from contextlib import asynccontextmanager
import httpx
import uvicorn

from patient_ops_agent.api import create_agent_app
from patient_ops_agent.clock import AdvancingClock, runtime_clock
from patient_ops_agent.demo import DemoScenarioController, FailureInjector
from patient_ops_agent.gateways import ClinicCoreGateway, PatientOpsGateway, CircuitBreaker, CircuitBreakerConfig
from patient_ops_agent.llm import (DeepSeekUnderstandingProvider, ResilientUnderstandingProvider,
                                   RuleBasedUnderstandingProvider)
from patient_ops_agent.policy import PolicyEngine
from patient_ops_agent.mocks import ClinicCoreData, PatientOpsData, create_clinic_core_app, create_patient_ops_app
from patient_ops_agent.persistence import PostgresStore, SQLiteStore
from patient_ops_agent.ratelimit import FixedWindowRateLimiter
from patient_ops_agent.settings import Settings
from patient_ops_agent.worker import NotificationSender, OutboxWorker
from patient_ops_agent.workflow import AgentWorkflow
from patient_ops_agent.models import WorkflowStep

logger = logging.getLogger(__name__)


def build_app():
    settings = Settings(); settings.validate_llm_configuration(); settings.validate_storage_configuration(); settings.validate_lark_configuration(); settings.validate_dynamic_demo_configuration()
    breaker = CircuitBreaker(default_config=CircuitBreakerConfig(
        failure_threshold=settings.circuit_failure_threshold,
        recovery_timeout_seconds=settings.circuit_recovery_timeout_seconds))
    clock = runtime_clock(settings.uses_sqlite, settings.llm_provider, settings.demo_business_clock, settings.dynamic_demo)
    metrics_clock = AdvancingClock(clock.now()) if settings.uses_sqlite and not settings.dynamic_demo else clock
    failure_injector = FailureInjector() if settings.uses_sqlite else None
    if settings.uses_sqlite:
        store = SQLiteStore(settings.agent_database_url)
        patient_data = PatientOpsData(database_url=settings.patient_ops_database_url)
        clinic_data = ClinicCoreData(database_url=settings.clinic_core_database_url,
                                     failure_injector=failure_injector, dynamic_demo=settings.dynamic_demo,
                                     clock=clock)
        patient_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_patient_ops_app(patient_data)), base_url="http://patient-ops-local"
        )
        clinic_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_clinic_core_app(clinic_data)), base_url="http://clinic-core-local"
        )
    else:
        store = PostgresStore(settings.agent_database_url)
        patient_client = httpx.AsyncClient(base_url=settings.patient_ops_base_url, timeout=5)
        clinic_client = httpx.AsyncClient(base_url=settings.clinic_core_base_url, timeout=5)
    rule_provider = RuleBasedUnderstandingProvider(clock)
    if settings.llm_provider == "deepseek":
        # A public endpoint must not hand a patient to an operator just because
        # the model API hiccuped, so the paid provider degrades to the rules and
        # its circuit stops paying for calls that are known to fail.
        breaker.configure("llm_understanding", CircuitBreakerConfig(
            failure_threshold=settings.llm_failure_threshold,
            recovery_timeout_seconds=settings.llm_recovery_timeout_seconds))
        provider = ResilientUnderstandingProvider(
            DeepSeekUnderstandingProvider(settings.deepseek_api_key.get_secret_value(), settings.deepseek_model,
                                          settings.deepseek_base_url, settings.llm_timeout_seconds),
            rule_provider, breaker=breaker, max_attempts=settings.llm_max_attempts,
            fallback_enabled=settings.llm_fallback_enabled)
    else:
        provider = rule_provider
    workflow = AgentWorkflow(store, PatientOpsGateway(patient_client, breaker), ClinicCoreGateway(clinic_client, breaker), provider,
                             PolicyEngine(), clock, settings.confirmation_ttl_seconds, settings.max_retry_attempts)
    worker = None
    demo_controller = None
    if settings.uses_sqlite:
        notifier = NotificationSender(failure_injector)
        worker_gateway = PatientOpsGateway(patient_client, breaker)
        if settings.lark_synthetic_sync_enabled:
            from patient_ops_agent.integrations.lark_base import LarkBaseWriteback, PatientOpsWithLark
            worker_gateway = PatientOpsWithLark(worker_gateway, LarkBaseWriteback(settings.lark_base_token, settings.lark_table_id))
        worker = OutboxWorker(store, worker_gateway, notifier, metrics_clock,
                              settings.max_retry_attempts, settings.outbox_lease_seconds, settings.outbox_batch_size)
        demo_controller = DemoScenarioController(
            failure_injector,
            enabled=settings.enable_demo_scenarios and settings.app_env != "production",
            max_retry_attempts=settings.max_retry_attempts,
        )

    @asynccontextmanager
    async def lifespan(app):
        stop = asyncio.Event()
        task = None
        if worker:
            # SQLite is the single-process demo profile. Recover writes left in flight
            # before accepting requests so they cannot race with a new command.
            for run in store.list_runs():
                if run.operation_id and run.workflow_step in (
                    WorkflowStep.EXECUTING_CORE_ACTION, WorkflowStep.RECONCILING_CORE_RESULT
                ):
                    await workflow.reconcile(run.id, f"RECOVERY-{run.id}")
            async def consume() -> None:
                while not stop.is_set():
                    try:
                        await worker.process_once()
                    except Exception as exc:
                        logger.error("local worker iteration failed: %s", type(exc).__name__)
                    await asyncio.sleep(settings.outbox_poll_interval_seconds)

            task = asyncio.create_task(consume())
        try:
            yield
        finally:
            stop.set()
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            await patient_client.aclose()
            await clinic_client.aclose()
            store.dispose()

    rate_limiter = FixedWindowRateLimiter() if settings.rate_limit_enabled else None
    app = create_agent_app(workflow, store, clock, settings.actor_token_signing_secret.get_secret_value(), lifespan,
                           demo_controller=demo_controller, metrics_clock=metrics_clock,
                           rate_limiter=rate_limiter,
                           rate_limits={"login_per_minute": settings.rate_limit_login_per_minute,
                                        "message_per_minute": settings.rate_limit_message_per_minute})
    app.state.llm_provider = provider
    app.state.patient_client = patient_client
    app.state.clinic_client = clinic_client
    app.state.store = store
    app.state.local_worker = worker
    return app


app = build_app()


def run() -> None:
    uvicorn.run("patient_ops_agent.main:app", host="0.0.0.0", port=8000)

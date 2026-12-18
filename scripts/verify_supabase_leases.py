from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier
from uuid import uuid4
import asyncio
import httpx
import select
import subprocess
import sys
import time
from sqlalchemy import text
from patient_ops_agent.settings import Settings
from patient_ops_agent.db import create_database_engine
from patient_ops_agent.persistence.sql import SqlStore
from patient_ops_agent.domain.models import AgentRun, OutboxEvent, OutboxStatus
from patient_ops_agent.domain.store import StateVersionConflict
from patient_ops_agent.clock import FixedClock
from patient_ops_agent.gateways import ClinicCoreGateway, PatientOpsGateway
from patient_ops_agent.llm import RuleBasedUnderstandingProvider
from patient_ops_agent.mocks import ClinicCoreData, PatientOpsData, create_clinic_core_app, create_patient_ops_app
from patient_ops_agent.policy import PolicyEngine
from patient_ops_agent.security import ActorContext
from patient_ops_agent.workflow import AgentWorkflow
from patient_ops_agent.worker import recover_uncertain_once

url=Settings().supabase_admin_database_url
schema='p1_verify_'+uuid4().hex[:16]
engine=create_database_engine(url)
class IsolatedStore(SqlStore):
    def _table(self,name): return f'{schema}.{name}'
store=None
created=False
try:
    with engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA {schema}'))
        created=True
        conn.execute(text(f'CREATE TABLE {schema}.outbox_events (id text PRIMARY KEY, payload jsonb NOT NULL)'))
        conn.execute(text(f'CREATE TABLE {schema}.agent_runs (id text PRIMARY KEY, conversation_id text NOT NULL, patient_id text NOT NULL, state_version integer NOT NULL, started_at timestamptz NOT NULL, payload jsonb NOT NULL)'))
        conn.execute(text(f'CREATE TABLE {schema}.manual_tasks (id text PRIMARY KEY, payload jsonb NOT NULL)'))
        conn.execute(text(f'CREATE TABLE {schema}.conversations (id text PRIMARY KEY, actor_id text, patient_id text, created_at timestamptz, payload jsonb NOT NULL)'))
        conn.execute(text(f'CREATE TABLE {schema}.confirmations (id text PRIMARY KEY, payload jsonb NOT NULL)'))
        conn.execute(text(f'CREATE TABLE {schema}.trace_events (seq bigserial PRIMARY KEY, run_id text NOT NULL, payload jsonb NOT NULL)'))
        conn.execute(text(f'CREATE TABLE {schema}.tool_executions (id text PRIMARY KEY, run_id text, operation_id text, payload jsonb NOT NULL)'))
    store=IsolatedStore(url)
    now=datetime.fromisoformat('2026-08-14T09:00:00+08:00')
    run=store.save_run(AgentRun(id='run',conversation_id='conv',patient_id='synthetic',actor_id='actor',verification_level='CHANNEL_AUTHENTICATED',verified_at=now,started_at=now))
    store.add_outbox(OutboxEvent(id='event',run_id='run',operation_id='op',event_type='WRITEBACK',payload={},next_attempt_at=now,created_at=now))
    barrier=Barrier(2)
    def claim(owner):
        barrier.wait()
        return store.claim_outbox(now,owner,10)
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims=list(pool.map(claim,['one','two']))
    assert sum(x is not None for x in claims)==1
    old=next(x for x in claims if x)
    assert store.claim_outbox(now+timedelta(seconds=9),'new',10) is None
    new=store.claim_outbox(now+timedelta(seconds=11),'new',10)
    assert new
    old.status=OutboxStatus.SUCCEEDED
    try:
        store.complete_outbox_attempt(run,old,None)
        raise AssertionError('stale worker was accepted')
    except StateVersionConflict:
        pass
    new.status=OutboxStatus.SUCCEEDED
    store.complete_outbox_attempt(run,new,None)
    assert store.list_outbox()[0].status is OutboxStatus.SUCCEEDED
    print('Supabase concurrent claim, lease expiry and stale-owner fencing passed')

    crash_time = datetime.now().astimezone()
    store.add_outbox(OutboxEvent(id='crash-event', run_id='run', operation_id='op-crash', event_type='WRITEBACK',
                                 payload={}, next_attempt_at=crash_time, created_at=crash_time))
    child_code = '''
import sys, time
from datetime import datetime
from patient_ops_agent.settings import Settings
from patient_ops_agent.persistence.sql import SqlStore
schema = sys.argv[1]
class TestStore(SqlStore):
    def _table(self, name): return f"{schema}.{name}"
store = TestStore(Settings().supabase_admin_database_url)
event = store.claim_outbox(datetime.now().astimezone(), "crashed-worker", 2)
print("CLAIMED" if event and event.id == "crash-event" else "FAILED", flush=True)
time.sleep(60)
'''
    process = subprocess.Popen([sys.executable, '-u', '-c', child_code, schema], stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True)
    try:
        ready, _, _ = select.select([process.stdout], [], [], 20)
        if not ready or process.stdout.readline().strip() != 'CLAIMED':
            raise AssertionError('child worker could not claim synthetic event')
    finally:
        process.terminate()
        process.wait(timeout=10)
        process.stdout.close()
        process.stderr.close()
    assert process.poll() is not None
    time.sleep(2.1)
    after_crash = store.claim_outbox(datetime.now().astimezone(), 'recovery-worker', 10)
    assert after_crash and after_crash.id == 'crash-event'
    print('Supabase event reclaimed after terminating a worker process')

    async def verify_recovery():
        clock = FixedClock(now)
        patient_data, clinic_data = PatientOpsData(), ClinicCoreData()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_patient_ops_app(patient_data)), base_url='http://patient') as patient_client:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_clinic_core_app(clinic_data)), base_url='http://clinic') as clinic_client:
                workflow = AgentWorkflow(store, PatientOpsGateway(patient_client), ClinicCoreGateway(clinic_client),
                                         RuleBasedUnderstandingProvider(clock), PolicyEngine(), clock)
                actor = ActorContext(actor_id='ACTOR-P1001', patient_id='P1001',
                                     verification_level='CHANNEL_AUTHENTICATED', verified_at=now)
                conversation = await workflow.create_conversation(actor, 'web_simulator')
                run = await workflow.message(conversation.id, actor, '我想预约明天下午洗牙', 'trace')
                slot = run.candidate_slots[0]
                run = await workflow.select_slot(run.id, actor, slot['id'], slot['version'], run.state_version, 'trace')
                save = store.save_run_with_outbox
                def interrupted(*args): raise RuntimeError('synthetic interruption')
                store.save_run_with_outbox = interrupted
                try:
                    await workflow.confirm(run.id, actor, run.confirmation_id, run.state_version, 'trace')
                    raise AssertionError('interruption was not triggered')
                except RuntimeError as exc:
                    assert str(exc) == 'synthetic interruption'
                finally:
                    store.save_run_with_outbox = save
                assert await recover_uncertain_once(store, workflow, clock, 30, 60) == 0
                clock.value += timedelta(seconds=31)
                assert await recover_uncertain_once(store, workflow, clock, 30, 60) == 1
                restored = store.get_run(run.id)
                assert restored.core_business_status.value == 'SUCCEEDED'
                assert len(clinic_data.operations) == 1
                assert len(store.list_outbox(run.id)) == 2
                print('Supabase interrupted core write reconciled with original operation')

    asyncio.run(verify_recovery())
finally:
    if store: store.dispose()
    if created:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS {schema} CASCADE'))
        print('Isolated synthetic schema removed')
    engine.dispose()

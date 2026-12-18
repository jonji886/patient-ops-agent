from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier

import pytest
from sqlalchemy import text

from patient_ops_agent.domain.models import AgentRun, ManualTask, OutboxEvent, OutboxStatus
from patient_ops_agent.persistence import SQLiteStore
from patient_ops_agent.domain.store import StateVersionConflict


def test_sqlite_competing_operators_claim_once(tmp_path):
    store = SQLiteStore(f"sqlite:///{tmp_path / 'claim.db'}")
    now = datetime.fromisoformat("2026-08-14T09:00:00+08:00")
    store.add_manual_task(ManualTask(id="task", run_id="run", patient_id="patient", reason_code="TEST", created_at=now))
    barrier = Barrier(2)

    def claim(operator):
        barrier.wait()
        return store.claim_manual_task("task", operator)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, ["one", "two"]))
    assert sum(result is not None for result in results) == 1
    assert store.get_manual_task("task").assigned_operator_id in {"one", "two"}
    store.dispose()


def test_outbox_lease_claim_and_stale_owner_fencing(tmp_path):
    store = SQLiteStore(f"sqlite:///{tmp_path / 'outbox.db'}")
    now = datetime.fromisoformat("2026-08-14T09:00:00+08:00")
    run = AgentRun(id="run", conversation_id="conv", patient_id="patient", actor_id="actor",
                   verification_level="CHANNEL_AUTHENTICATED", verified_at=now, started_at=now)
    run = store.save_run(run)
    store.add_outbox(OutboxEvent(id="event", run_id=run.id, operation_id="op", event_type="WRITEBACK",
                                payload={}, next_attempt_at=now, created_at=now))
    barrier = Barrier(2)

    def claim(owner):
        barrier.wait()
        return store.claim_outbox(now, owner, 10)

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = list(pool.map(claim, ["one", "two"]))
    assert sum(item is not None for item in attempts) == 1
    old = next(item for item in attempts if item is not None)
    assert store.claim_outbox(now + timedelta(seconds=9), "new", 10) is None
    new = store.claim_outbox(now + timedelta(seconds=11), "new", 10)
    assert new and new.id == old.id
    old.status = OutboxStatus.SUCCEEDED
    with pytest.raises(StateVersionConflict):
        store.complete_outbox_attempt(run, old, None)
    new.status = OutboxStatus.SUCCEEDED
    store.complete_outbox_attempt(run, new, None)
    assert store.list_outbox()[0].status is OutboxStatus.SUCCEEDED
    store.dispose()


def test_outbox_failure_and_task_creation_roll_back_together(tmp_path):
    store = SQLiteStore(f"sqlite:///{tmp_path / 'transaction.db'}")
    now = datetime.fromisoformat("2026-08-14T09:00:00+08:00")
    run = AgentRun(id="run", conversation_id="conv", patient_id="patient", actor_id="actor",
                   verification_level="CHANNEL_AUTHENTICATED", verified_at=now, started_at=now)
    run = store.save_run(run)
    event = OutboxEvent(id="event", run_id=run.id, operation_id="op", event_type="WRITEBACK",
                        payload={}, next_attempt_at=now, created_at=now)
    store.add_outbox(event)
    task = ManualTask(id="task", run_id=run.id, patient_id=run.patient_id, reason_code="SIDE_EFFECT_FAILED", created_at=now)
    run.manual_task_id = task.id
    event.status = OutboxStatus.FAILED_NEEDS_HUMAN
    with store.engine.begin() as conn:
        conn.execute(text("CREATE TRIGGER reject_task BEFORE INSERT ON agent_ops_manual_tasks BEGIN SELECT RAISE(ABORT, 'simulated crash'); END"))
    with pytest.raises(Exception, match="simulated crash"):
        store.complete_outbox_attempt(run, event, task)
    assert store.get_run("run").manual_task_id is None
    assert store.list_outbox("run")[0].status is OutboxStatus.PENDING
    assert store.get_manual_task("task") is None
    store.dispose()

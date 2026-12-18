from datetime import timedelta

import httpx
import pytest

from patient_ops_agent.api.app import _admin_dashboard
from patient_ops_agent.gateways import GatewayError
from patient_ops_agent.security import ActorContext, issue_actor_token

pytestmark = pytest.mark.asyncio


def operator(sut, name, request):
    actor = ActorContext(actor_id=name, role="OPERATOR", verified_at=sut.clock.now(),
                         verification_level="CHANNEL_AUTHENTICATED")
    return {"Authorization": "Bearer " + issue_actor_token(actor, "test-secret"), "X-Request-ID": request}


async def test_consent_outage_never_replays_verified_booking(sut, monkeypatch):
    async def unavailable(*args):
        raise GatewayError("UPSTREAM_UNAVAILABLE", "offline", True)

    monkeypatch.setattr(sut.workflow.patient_ops, "consent", unavailable)
    monkeypatch.setattr(sut.worker.patient_ops, "consent", unavailable)
    run = await sut.prepare_creation()
    result = (await sut.confirm(run)).json()
    assert result["core_business_status"] == "SUCCEEDED"
    assert len(sut.store.tool_executions) == 1
    assert len(sut.store.list_outbox()) == 2
    for _ in range(4):
        await sut.worker.process_once()
        sut.clock.value += timedelta(seconds=10)
    assert not sut.store.pending_outbox()
    assert not sut.notifier.messages
    saved = sut.store.get_run(run["run_id"])
    assert saved.writeback_status == "SUCCEEDED"
    assert saved.notification_status == "FAILED_NEEDS_HUMAN"
    assert len(sut.store.list_manual_tasks()) == 1
    assert saved.manual_task_id == sut.store.list_manual_tasks()[0].id
    assert max(e.attempt_count for e in sut.store.list_outbox()) == 3
    url = "/api/v1/manual-tasks/" + saved.manual_task_id
    assert (await sut.client.post(url + "/assign", headers=operator(sut, "OP-1", "repair-claim"))).status_code == 200
    assert (await sut.client.post(url + "/resolve", headers=operator(sut, "OP-1", "repair-resolve"),
                                  json={"resolution": "已核实后续处理"})).status_code == 200
    response = await sut.client.post(url + "/return-to-agent", headers=operator(sut, "OP-1", "repair-return"))
    assert response.status_code == 409
    assert sut.store.get_run(run["run_id"]).core_business_status == "SUCCEEDED"


@pytest.mark.parametrize("allowed,expected", [(False, "NOT_REQUIRED"), ("false", "RETRY_SCHEDULED")])
async def test_worker_fails_closed_on_consent(sut, monkeypatch, allowed, expected):
    async def consent(*args):
        return {"allowed": allowed}
    await sut.confirm(await sut.prepare_creation())
    monkeypatch.setattr(sut.worker.patient_ops, "consent", consent)
    await sut.worker.process_once()
    assert not sut.notifier.messages
    assert sut.store.list_runs()[0].notification_status == expected


async def test_verification_read_timeout_does_not_resubmit(sut, monkeypatch):
    async def unavailable(*args):
        raise httpx.ReadTimeout("read timeout")
    run = await sut.prepare_creation()
    monkeypatch.setattr(sut.workflow.clinic, "appointment", unavailable)
    result = (await sut.confirm(run)).json()
    assert result["execution_owner"] == "OPERATOR"
    assert result["core_business_status"] == "OUTCOME_UNKNOWN"
    assert len(sut.store.tool_executions) == 1
    assert not sut.store.list_outbox()


async def test_non_retryable_external_write_creates_manual_task_once(sut, monkeypatch):
    async def unknown(*args):
        raise GatewayError('LARK_SYNC_FAILED', 'result unknown', False, 'UNKNOWN')
    await sut.confirm(await sut.prepare_creation())
    monkeypatch.setattr(sut.worker.patient_ops, 'writeback', unknown)
    await sut.worker.process_once()
    await sut.worker.process_once()
    event = next(event for event in sut.store.list_outbox() if event.event_type == 'WRITEBACK')
    assert event.status == 'FAILED_NEEDS_HUMAN'
    assert event.attempt_count == 1
    assert len(sut.store.list_manual_tasks()) == 1


async def test_lark_timeout_does_not_automatically_retry_uncertain_write(sut, monkeypatch):
    import asyncio
    async def timeout(*args):
        raise asyncio.TimeoutError()
    await sut.confirm(await sut.prepare_creation())
    monkeypatch.setattr(sut.worker.patient_ops, 'writeback', timeout)
    monkeypatch.setattr(sut.worker.patient_ops, 'timeout_requires_review', True, raising=False)
    await sut.worker.process_once()
    event = next(event for event in sut.store.list_outbox() if event.event_type == 'WRITEBACK')
    assert event.status == 'FAILED_NEEDS_HUMAN'
    assert event.attempt_count == 1


async def test_task_owner_and_repeat_handoff(sut):
    conv = await sut.conversation()
    run = (await sut.send(conv, "转人工", "start")).json()["run"]
    url = "/api/v1/manual-tasks/" + run["manual_task_id"]
    async def act(action, name="OP-1"):
        return await sut.client.post(url + "/" + action, headers=operator(sut, name, action),
            json={"resolution": "已核实"} if action == "resolve" else None)
    assert (await act("resolve")).status_code == 409
    assert (await act("assign")).status_code == 200
    assert (await act("assign", "OP-2")).status_code == 409
    assert (await act("resolve", "OP-2")).status_code == 403
    assert (await act("resolve")).status_code == 200
    assert (await act("return-to-agent", "OP-2")).status_code == 403
    assert (await act("return-to-agent")).status_code == 202
    second = (await sut.send(conv, "请再转人工", "again")).json()["run"]
    assert second["execution_owner"] == "OPERATOR"
    assert second["manual_task_id"] != run["manual_task_id"]
    assert len(sut.store.list_manual_tasks("OPEN")) == 1
    assert (await act("resolve")).status_code == 409


async def test_dashboard_distinguishes_existing_booking(sut):
    await sut.confirm(await sut.prepare_creation())
    await sut.worker.process_once()
    c = await sut.conversation("second")
    await sut.send(c, "明天下午洗牙", "repeat")
    dashboard = _admin_dashboard(sut.store, sut.clock)
    metrics = dashboard["metrics"]
    assert metrics["successful_appointments"] == 1
    assert metrics["existing_appointment_hits"] == 1
    assert metrics["appointment_completion_rate"] == 100
    assert dashboard["daily_trend"][0]["successful_appointments"] == 1


async def test_dashboard_excludes_unfinished_runs_and_deduplicates_business_ids(sut):
    run = await sut.prepare_creation()
    await sut.confirm(run)
    await sut.worker.process_once()
    original = sut.store.get_run(run["run_id"])
    duplicate = original.model_copy(deep=True, update={"id": "another-run"})
    sut.store.save_run(duplicate)
    unfinished = original.model_copy(deep=True, update={"id": "unfinished", "run_status": "WAITING_HUMAN"})
    # Use the enum to mirror a persisted, partially recovered run.
    from patient_ops_agent.models import AgentRunStatus
    unfinished.run_status = AgentRunStatus.WAITING_HUMAN
    sut.store.save_run(unfinished)
    result = _admin_dashboard(sut.store, sut.clock)
    assert result["metrics"]["successful_appointments"] == 1
    assert result["metrics"]["appointment_completion_rate"] == 100.0
    assert result["daily_trend"][0]["successful_appointments"] == 1
    assert next(item["count"] for item in result["funnel"] if item["key"] == "APPOINTMENT_SUCCEEDED") == 2


async def test_dashboard_no_terminal_requests_has_no_completion_rate(sut):
    await sut.prepare_creation()
    assert _admin_dashboard(sut.store, sut.clock)["metrics"]["appointment_completion_rate"] is None


async def test_operational_metrics_are_admin_only_and_mask_payloads(sut):
    await sut.confirm(await sut.prepare_creation())
    response = await sut.client.get('/api/v1/admin/health-metrics', headers=sut.headers('patient-metrics'))
    assert response.status_code == 403
    actor = ActorContext(actor_id='admin', role='ADMIN', verification_level='CHANNEL_AUTHENTICATED',
                         verified_at=sut.clock.now())
    headers = {'Authorization': 'Bearer ' + issue_actor_token(actor, 'test-secret')}
    result = await sut.client.get('/api/v1/admin/health-metrics', headers=headers)
    assert result.status_code == 200
    assert result.json()['pending_outbox'] == 2
    assert result.json()['tools'][0]['calls'] == 1
    assert result.json()['understanding']['calls'] == 1
    assert result.json()['understanding']['p95_ms'] is not None
    assert 'P1001' not in result.text
    sut.clock.value += timedelta(seconds=301)
    overdue = (await sut.client.get('/api/v1/admin/health-metrics', headers=headers)).json()
    assert any(item['code'] == 'OUTBOX_BACKLOG_OVER_5_MINUTES' for item in overdue['alerts'])
    await sut.worker.process_once()
    assert (await sut.client.get('/api/v1/admin/health-metrics', headers=headers)).json()['pending_outbox'] == 0


async def test_revision_discards_implicit_doctor_and_confirmation(sut):
    run = await sut.prepare_creation()
    assert run["candidate_slots"][0]["doctor_name"] == "张医生"
    updated = (await sut.send(run["conversation_id"], "改成后天上午", "revise")).json()["run"]
    assert updated["confirmation_id"] is None and updated["selected_slot_id"] is None
    assert updated["candidate_slots"][0]["doctor_name"] == "李医生"
    assert sut.store.get_confirmation(run["confirmation_id"]).status == "INVALIDATED"
    assert (await sut.confirm({**run, "state_version": updated["state_version"]})).status_code == 409
    assert not sut.store.tool_executions


async def test_revision_preserves_explicit_doctor_preference(sut):
    conv = await sut.conversation("doctor-preference")
    initial = (await sut.send(conv, "明天下午找张医生洗牙", "explicit-doctor")).json()["run"]
    slot = initial["candidate_slots"][0]
    selected = (await sut.client.post(
        f"/api/v1/runs/{initial['run_id']}/slot-selection",
        json={"slot_id": slot["id"], "slot_version": slot["version"]},
        headers=sut.headers("select-doctor", initial["state_version"]),
    )).json()
    revised = (await sut.send(conv, "改成后天上午", "revise-doctor")).json()["run"]
    assert revised["confirmation_id"] is None
    assert revised["selected_slot_id"] is None
    assert revised["candidate_slots"] == []
    assert sut.store.get_confirmation(selected["confirmation_id"]).status == "INVALIDATED"

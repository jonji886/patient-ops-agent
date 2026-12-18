import httpx
import pytest
from datetime import timedelta

from patient_ops_agent.worker import recover_uncertain_once


@pytest.mark.asyncio
async def test_transport_timeout_after_commit_reconciles(sut, monkeypatch):
    run = await sut.prepare_creation()
    original_post = sut.workflow.clinic.client.post

    async def lost_response(url, **kwargs):
        response = await original_post(url, **kwargs)
        if url == "/api/v1/appointments":
            raise httpx.ReadTimeout("response lost")
        return response

    monkeypatch.setattr(sut.workflow.clinic.client, "post", lost_response)
    result = await sut.confirm(run)
    assert result.status_code == 202
    assert result.json()["core_business_status"] == "SUCCEEDED"
    assert len(sut.clinic_data.appointments) == 2


@pytest.mark.asyncio
async def test_model_failure_transfers_to_operator(sut, monkeypatch):
    async def fail(_request):
        raise httpx.ReadTimeout("model timed out")

    monkeypatch.setattr(sut.workflow.understanding, "understand", fail)
    conversation = await sut.conversation()
    result = await sut.send(conversation, "我想预约", "model-failure")
    assert result.status_code == 202
    assert result.json()["run"]["execution_owner"] == "OPERATOR"
    assert not sut.store.tool_executions


@pytest.mark.asyncio
async def test_delayed_recovery_reuses_committed_operation(sut, monkeypatch):
    run = await sut.prepare_creation()
    save = sut.store.save_run_with_outbox
    def interrupted(*args):
        raise RuntimeError('process interrupted before outbox commit')
    monkeypatch.setattr(sut.store, 'save_run_with_outbox', interrupted)
    with pytest.raises(RuntimeError):
        await sut.confirm(run)
    monkeypatch.setattr(sut.store, 'save_run_with_outbox', save)
    assert await recover_uncertain_once(sut.store, sut.workflow, sut.clock, 30, 60) == 0
    sut.clock.value += timedelta(seconds=31)
    assert await recover_uncertain_once(sut.store, sut.workflow, sut.clock, 30, 60) == 1
    restored = sut.store.get_run(run['run_id'])
    assert restored.core_business_status == 'SUCCEEDED'
    assert len(sut.clinic_data.operations) == 1
    assert len(sut.store.list_outbox(run['run_id'])) == 2
    assert await recover_uncertain_once(sut.store, sut.workflow, sut.clock, 30, 60) == 0

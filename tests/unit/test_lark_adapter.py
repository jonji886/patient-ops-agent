import pytest

from patient_ops_agent.gateways import GatewayError
from patient_ops_agent.integrations.lark_base import LarkBaseWriteback
from patient_ops_agent.settings import Settings

PAYLOAD = {'operation_id': 'OP-1', 'business_id': 'A-1', 'task_type': 'CREATE_APPOINTMENT',
           'task_status': 'SUCCEEDED', 'occurred_at': '2026-08-14T09:00:00+08:00',
           'patient_id': 'P-SENSITIVE'}


@pytest.mark.asyncio
async def test_adapter_sends_only_allowlisted_fields_and_avoids_existing_event(monkeypatch):
    adapter = LarkBaseWriteback('base123', 'tbl123')
    calls = []
    async def request(command, *args):
        calls.append((command, args))
        if command == '+record-search':
            return {'has_more': False, 'data': [['unrelated']]}
        return {'record_id_list': ['rec1']}
    monkeypatch.setattr(adapter, '_call', request)
    result = await adapter.writeback(PAYLOAD, 'event-1')
    assert result['idempotent_replay'] is False
    assert 'P-SENSITIVE' not in str(calls)
    async def existing(command, *args):
        assert command == '+record-search'
        return {'has_more': False, 'data': [['event-1']]}
    monkeypatch.setattr(adapter, '_call', existing)
    assert (await adapter.writeback(PAYLOAD, 'event-1'))['idempotent_replay'] is True


@pytest.mark.asyncio
async def test_ambiguous_search_requires_manual_review(monkeypatch):
    adapter = LarkBaseWriteback('base123', 'tbl123')
    async def truncated(*args): return {'has_more': True, 'data': []}
    monkeypatch.setattr(adapter, '_call', truncated)
    with pytest.raises(GatewayError) as error:
        await adapter.writeback(PAYLOAD, 'event-1')
    assert not error.value.retryable


def test_integration_cannot_run_in_production():
    settings = Settings(_env_file=None, app_env='production', lark_synthetic_sync_enabled=True,
                        lark_base_token='base123', lark_table_id='tbl123')
    with pytest.raises(ValueError): settings.validate_lark_configuration()

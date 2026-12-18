"""Synthetic-data Feishu Base adapter using the locally authorized lark-cli.

Base has no uniqueness constraint for event IDs. This adapter performs a lookup
before a create, but an interrupted process or delayed search indexing can
still produce duplicates. Unknown create outcomes require human review.
"""
import asyncio
import json
import re
from typing import Any, Dict

from patient_ops_agent.gateways import GatewayError


class LarkBaseWriteback:
    def __init__(self, base_token: str, table_id: str, timeout: float = 15.0):
        if not re.fullmatch(r'[A-Za-z0-9]+', base_token) or not re.fullmatch(r'tbl[A-Za-z0-9]+', table_id):
            raise ValueError('invalid Base or table identifier')
        self.base_token, self.table_id, self.timeout = base_token, table_id, timeout

    async def _call(self, command: str, *args: str) -> Dict[str, Any]:
        try:
            process = await asyncio.create_subprocess_exec(
                'lark-cli', 'base', command, '--as', 'user', '--base-token', self.base_token,
                '--table-id', self.table_id, *args, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE)
            try:
                stdout, _ = await asyncio.wait_for(process.communicate(), self.timeout)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                process.kill()
                await process.wait()
                raise
            body = json.loads(stdout)
            if process.returncode != 0 or body.get('ok') is not True:
                raise ValueError('CLI request failed')
            return body['data']
        except (OSError, ValueError, KeyError, json.JSONDecodeError, asyncio.TimeoutError) as exc:
            raise GatewayError('LARK_SYNC_FAILED', 'Feishu Base request needs review', False, 'UNKNOWN') from exc

    async def writeback(self, payload: Dict[str, Any], key: str) -> Dict[str, Any]:
        fields = {'事件编号': key, '业务操作编号': payload.get('operation_id'),
                  '预约编号': payload.get('business_id'), '任务类型': payload.get('task_type'),
                  '处理状态': payload.get('task_status'), '发生时间': payload.get('occurred_at')}
        if not all(isinstance(value, str) and value and len(value) <= 200 for value in fields.values()):
            raise GatewayError('INVALID_REQUEST', 'incomplete Feishu record', False)
        data = await self._call('+record-search', '--keyword', key, '--search-field', '事件编号',
                                '--field-id', '事件编号', '--limit', '200', '--format', 'json')
        if data.get('has_more'):
            raise GatewayError('LARK_SYNC_FAILED', 'Feishu search truncated', False, 'UNKNOWN')
        matches = sum(1 for row in data.get('data', []) if row and row[0] == key)
        if matches > 1:
            raise GatewayError('LARK_SYNC_FAILED', 'duplicate Feishu event requires review', False, 'UNKNOWN')
        if matches == 1:
            return {'idempotent_replay': True}
        result = await self._call('+record-batch-create', '--json', json.dumps({'create_records': [fields]}, ensure_ascii=False))
        if len(result.get('record_id_list', [])) != 1:
            raise GatewayError('LARK_SYNC_FAILED', 'Feishu create result needs review', False, 'UNKNOWN')
        return {'idempotent_replay': False}


class PatientOpsWithLark:
    timeout_requires_review = True

    def __init__(self, patient_ops, lark: LarkBaseWriteback):
        self.patient_ops, self.lark = patient_ops, lark

    async def consent(self, *args):
        return await self.patient_ops.consent(*args)

    async def writeback(self, payload: Dict[str, Any], key: str):
        result = await self.patient_ops.writeback(payload, key)
        await self.lark.writeback(payload, key)
        return result

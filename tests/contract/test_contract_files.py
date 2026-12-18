from pathlib import Path

import yaml
import jsonschema
import pytest

from patient_ops_agent.security import ActorContext, issue_actor_token


ROOT = Path(__file__).parents[2]
CONTRACT_DIR = ROOT / "contracts"


def test_openapi_contracts_are_yaml_documents_with_expected_version():
    for path in sorted(CONTRACT_DIR.glob("*.yaml")):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert document["openapi"] == "3.0.3"
        assert document["info"]["version"] == "0.1.0"


def test_public_contracts_expose_expected_service_boundaries():
    expected = {
        "agent-api.yaml": ["/api/v1/auth/demo-accounts", "/api/v1/auth/login", "/api/v1/conversations", "/api/v1/runs/{run_id}/appointment-selection"],
        "patient-ops-api.yaml": "/api/v1/agent-results",
        "clinic-core-api.yaml": "/api/v1/appointments",
    }

    for filename, paths in expected.items():
        document = yaml.safe_load((CONTRACT_DIR / filename).read_text(encoding="utf-8"))
        if isinstance(paths, str):
            paths = [paths]
        for path in paths:
            assert path in document["paths"]


@pytest.mark.asyncio
async def test_health_metrics_response_matches_documented_contract(sut):
    actor = ActorContext(actor_id="admin", role="ADMIN", verification_level="CHANNEL_AUTHENTICATED",
                         verified_at=sut.clock.now())
    response = await sut.client.get('/api/v1/admin/health-metrics', headers={
        'Authorization': 'Bearer ' + issue_actor_token(actor, 'test-secret')})
    assert response.status_code == 200
    document = yaml.safe_load((CONTRACT_DIR / 'agent-api.yaml').read_text(encoding='utf-8'))
    schema = document['paths']['/api/v1/admin/health-metrics']['get']['responses']['200']['content']['application/json']['schema']
    def normalize(value):
        if isinstance(value, dict):
            output = {key: normalize(item) for key, item in value.items() if key != 'nullable'}
            if value.get('nullable') and isinstance(output.get('type'), str):
                output['type'] = [output['type'], 'null']
            return output
        if isinstance(value, list): return [normalize(item) for item in value]
        return value
    jsonschema.validate(response.json(), normalize(schema))


@pytest.mark.asyncio
async def test_create_conversation_response_matches_contract(sut):
    response = await sut.client.post(
        "/api/v1/conversations",
        json={"channel": "web_simulator"},
        headers=sut.headers("contract-conversation"),
    )
    assert response.status_code == 201
    document = yaml.safe_load((CONTRACT_DIR / "agent-api.yaml").read_text(encoding="utf-8"))
    schema = {
        "components": document["components"],
        "allOf": [document["paths"]["/api/v1/conversations"]["post"]["responses"]["201"]
                  ["content"]["application/json"]["schema"]],
    }
    jsonschema.validate(response.json(), schema)

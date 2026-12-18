"""Dynamic synthetic demo: rolling slots and business-clock safety."""
from copy import deepcopy
from datetime import datetime, timedelta

import httpx
import pytest

from patient_ops_agent.clock import FixedClock, SystemClock, runtime_clock
from patient_ops_agent.domain import InMemoryStore
from patient_ops_agent.gateways import ClinicCoreGateway, PatientOpsGateway
from patient_ops_agent.llm import RuleBasedUnderstandingProvider
from patient_ops_agent.mocks import ClinicCoreData, PatientOpsData, create_clinic_core_app, create_patient_ops_app
from patient_ops_agent.policy import PolicyEngine
from patient_ops_agent.security import ActorContext
from patient_ops_agent.settings import Settings
from patient_ops_agent.workflow import AgentWorkflow
from patient_ops_agent.workflow.service import WorkflowError


def dt(value):
    return value if isinstance(value, datetime) else datetime.fromisoformat(value)


def normalized_slots(slots):
    return {key: {**slot, "start_at": dt(slot["start_at"]), "end_at": dt(slot["end_at"])}
            for key, slot in slots.items()}


def test_main_dynamic_demo_uses_system_clock_for_real_workflow(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    for name in ("AGENT", "PATIENT_OPS", "CLINIC_CORE"):
        monkeypatch.setenv(f"{name}_DATABASE_URL", f"sqlite:///{tmp_path / (name + '.db')}")
    monkeypatch.setenv("DYNAMIC_DEMO", "true")
    monkeypatch.setenv("LLM_PROVIDER", "fake")
    monkeypatch.setenv("ACTOR_TOKEN_SIGNING_SECRET", "dynamic-test-secret")
    now = [dt("2026-12-18T09:00:00+08:00")]
    monkeypatch.setattr(SystemClock, "now", lambda _self: now[0])
    from patient_ops_agent.main import build_app

    with TestClient(build_app()) as client:
        token = client.post("/api/v1/auth/login", json={"username": "patient", "password": "123456"}).json()["access_token"]
        headers = {"Authorization": f"Bearer {token}", "X-Request-ID": "dynamic-conversation"}
        conversation = client.post("/api/v1/conversations", json={"channel": "web_simulator"}, headers=headers).json()
        headers["X-Request-ID"] = "dynamic-message"
        run = client.post(f"/api/v1/conversations/{conversation['conversation_id']}/messages",
                          json={"message": "我想预约明天下午洗牙"}, headers=headers).json()["run"]
        assert run["candidate_slots"] and run["candidate_slots"][0]["start_at"].startswith("2026-12-19T")
        slot = run["candidate_slots"][0]
        headers.update({"X-Request-ID": "dynamic-select", "X-State-Version": str(run["state_version"])})
        run = client.post(f"/api/v1/runs/{run['run_id']}/slot-selection",
                          json={"slot_id": slot["id"], "slot_version": slot["version"]}, headers=headers).json()
        now[0] += timedelta(seconds=300)
        headers.update({"X-Request-ID": "dynamic-confirm", "X-State-Version": str(run["state_version"])})
        response = client.post(f"/api/v1/runs/{run['run_id']}/confirmations",
                               json={"confirmation_id": run["confirmation_id"]}, headers=headers)
        assert response.status_code == 409
        assert "expired" in response.json()["error"]["message"]


def test_standalone_clinic_entry_honors_dynamic_mode(tmp_path, monkeypatch):
    import importlib
    from fastapi.testclient import TestClient

    for name in ("AGENT", "PATIENT_OPS", "CLINIC_CORE"):
        monkeypatch.setenv(f"{name}_DATABASE_URL", f"sqlite:///{tmp_path / (name + '.db')}")
    monkeypatch.setenv("DYNAMIC_DEMO", "true")
    monkeypatch.setattr(SystemClock, "now", lambda _self: dt("2026-12-18T09:00:00+08:00"))
    module = importlib.import_module("patient_ops_agent.mocks.clinic_main")
    assert module.app.state.data.dynamic_demo
    with TestClient(module.app) as client:
        response = client.get("/api/v1/slots", params={"service_item_id": "SV-CLEANING",
                              "start_date": "2026-12-19", "period": "AFTERNOON"})
        assert response.status_code == 200
        assert response.json() and all(s["id"].startswith("DYN-20261219-") for s in response.json())
    module.app.state.data.persistence.engine.dispose()


def test_dynamic_mode_clock_and_supported_profiles():
    assert Settings(_env_file=None).dynamic_demo is False
    assert isinstance(runtime_clock(True, "fake", None, True), SystemClock)
    Settings(_env_file=None, dynamic_demo=True).validate_dynamic_demo_configuration()
    # The single-writer invariant is structural, not engine-specific: the
    # PostgreSQL profile runs exactly one clinic-core-mock replica owning the
    # clinic_core schema, so rolling slots are as safe there as on SQLite.
    Settings(_env_file=None, dynamic_demo=True,
             agent_database_url="postgresql://localhost/db",
             patient_ops_database_url="postgresql://localhost/db",
             clinic_core_database_url="postgresql://localhost/db").validate_dynamic_demo_configuration()
    # Production stays excluded: rolling synthetic slots are not real capacity.
    with pytest.raises(ValueError, match="production"):
        Settings(_env_file=None, dynamic_demo=True, app_env="production").validate_dynamic_demo_configuration()


def test_dynamic_demo_does_not_bypass_the_uniform_storage_profile_check():
    # Relaxing the engine restriction must not relax profile uniformity; mixing
    # SQLite and PostgreSQL is still rejected, by the storage check.
    settings = Settings(_env_file=None, dynamic_demo=True, agent_database_url="postgresql://localhost/db")

    settings.validate_dynamic_demo_configuration()

    with pytest.raises(ValueError, match="same SQLite or PostgreSQL profile"):
        settings.validate_storage_configuration()


@pytest.mark.asyncio
async def test_rolling_slots_repeat_cross_day_restart_and_preserve_booking(tmp_path):
    clock = FixedClock(dt("2026-12-18T14:30:00+08:00"))
    url = f"sqlite:///{tmp_path / 'clinic.db'}"
    data = ClinicCoreData(database_url=url, dynamic_demo=True, clock=clock)
    original_slots = deepcopy(data.slots)
    original_appointments = deepcopy(data.appointments)
    params = {"service_item_id": "SV-CLEANING", "start_date": "2026-12-19", "period": "AFTERNOON"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_clinic_core_app(data)), base_url="http://clinic") as client:
        first = (await client.get("/api/v1/slots", params=params)).json()
        assert first and first == (await client.get("/api/v1/slots", params=params)).json()
        today = (await client.get("/api/v1/slots", params={**params, "start_date": "2026-12-18"})).json()
        assert today and all(dt(slot["start_at"]) > clock.now() for slot in today)
        chosen = first[0]
        body = {"operation_id": "OP-DYN", "patient_id": "P1001", "clinic_id": chosen["clinic_id"],
                "service_item_id": chosen["service_item_id"], "doctor_id": chosen["doctor_id"],
                "slot_id": chosen["id"], "expected_slot_version": chosen["version"]}
        response = await client.post("/api/v1/appointments", json=body, headers={"Idempotency-Key": "OP-DYN"})
        assert response.status_code == 201
        appointment_id = response.json()["appointment_id"]
        assert chosen["id"] not in {s["id"] for s in (await client.get("/api/v1/slots", params=params)).json()}
        assert data.slots[chosen["id"]]["status"] == "BOOKED"
        assert data.slots[chosen["id"]]["version"] == chosen["version"] + 1
    assert all(data.slots[key] == value for key, value in original_slots.items())
    assert all(data.appointments[key] == value for key, value in original_appointments.items())
    saved_slots = deepcopy(data.slots)
    data.persistence.engine.dispose()

    clock.value += timedelta(days=1)
    reopened = ClinicCoreData(database_url=url, dynamic_demo=True, clock=clock)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_clinic_core_app(reopened)), base_url="http://clinic") as client:
        assert normalized_slots(reopened.slots) == normalized_slots(saved_slots)
        assert reopened.appointments[appointment_id]["status"] == "CONFIRMED"
        same_day = (await client.get("/api/v1/slots", params=params)).json()
        assert chosen["id"] not in {s["id"] for s in same_day}
        assert all(dt(s["start_at"]) > clock.now() for s in same_day)
        later = (await client.get("/api/v1/slots", params={**params, "start_date": "2026-12-20"})).json()
        assert later and all(s["id"].startswith("DYN-20261220-") for s in later)
        stale = await client.post("/api/v1/appointments", json={**body, "operation_id": "OP-STALE", "slot_id": today[0]["id"]}, headers={"Idempotency-Key": "OP-STALE"})
        assert stale.status_code == 409
    assert normalized_slots({key: reopened.slots[key] for key in saved_slots}) == normalized_slots(saved_slots)
    reopened.persistence.engine.dispose()


@pytest.mark.asyncio
async def test_generated_slots_avoid_existing_doctor_overlaps_and_bound_window():
    clock = FixedClock(dt("2026-08-14T09:00:00+08:00"))
    data = ClinicCoreData(dynamic_demo=True, clock=clock)
    original = deepcopy(data.slots)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_clinic_core_app(data)), base_url="http://clinic") as client:
        response = await client.get("/api/v1/slots", params={"service_item_id": "SV-CLEANING", "start_date": "2026-08-15", "end_date": "2099-01-01"})
        assert response.status_code == 200
        assert len(data.slots) < 250
    assert all(data.slots[key] == value for key, value in original.items())
    slots = list(data.slots.values())
    for i, slot in enumerate(slots):
        for other in slots[i + 1:]:
            if slot["id"].startswith("DYN-") or other["id"].startswith("DYN-"):
                if slot["doctor_id"] == other["doctor_id"] and slot["clinic_id"] == other["clinic_id"]:
                    assert dt(slot["end_at"]) <= dt(other["start_at"]) or dt(other["end_at"]) <= dt(slot["start_at"])


@pytest.mark.asyncio
async def test_dynamic_confirmation_ttl_expires_without_booking():
    clock = FixedClock(dt("2026-12-18T09:00:00+08:00"))
    clinic = ClinicCoreData(dynamic_demo=True, clock=clock)
    store = InMemoryStore()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_clinic_core_app(clinic)), base_url="http://clinic") as clinic_client, httpx.AsyncClient(transport=httpx.ASGITransport(app=create_patient_ops_app(PatientOpsData())), base_url="http://patient") as patient_client:
        workflow = AgentWorkflow(store, PatientOpsGateway(patient_client), ClinicCoreGateway(clinic_client),
                                 RuleBasedUnderstandingProvider(clock), PolicyEngine(), clock, confirmation_ttl_seconds=300)
        actor = ActorContext(actor_id="ACTOR-P1001", patient_id="P1001", verification_level="CHANNEL_AUTHENTICATED", verified_at=clock.now())
        conversation = await workflow.create_conversation(actor, "web_simulator")
        run = await workflow.message(conversation.id, actor, "我想预约明天下午洗牙", "TRACE-1")
        assert run.requested_date == "2026-12-19" and run.candidate_slots
        slot = run.candidate_slots[0]
        run = await workflow.select_slot(run.id, actor, slot["id"], slot["version"], run.state_version, "TRACE-2")
        clock.value += timedelta(seconds=300)
        with pytest.raises(WorkflowError, match="confirmation expired"):
            await workflow.confirm(run.id, actor, run.confirmation_id, run.state_version, "TRACE-3")
        assert clinic.slots[slot["id"]]["status"] == "AVAILABLE"
        assert len(clinic.appointments) == 1

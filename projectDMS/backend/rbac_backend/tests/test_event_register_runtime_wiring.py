"""The event register's settings reach production, and one service runs its worker.

Two gaps would have left the register unusable on the server: the production
compose file passed none of its settings to the containers, and only the web
process could start its worker. These guards keep both closed:

* every register setting reaches every backend service, off or empty by default;
* the worker entry point starts the register worker when flagged, and only then;
* only ``contract-worker`` is offered the flag.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[3]
BACKEND_SERVICES = ("backend", "contract-worker", "document-worker", "document-worker-canary")
SETTINGS = {
    "EVENT_REGISTER_ENABLED": "false",
    "EVENT_REGISTER_SCOPES": "",
    "EVENT_REGISTER_MODEL_PROPOSALS": "false",
    "EVENT_REGISTER_CLASSIFICATION": "false",
    "EVENT_REGISTER_GRAPH": "false",
    "EVENT_REGISTER_DRAFTING": "false",
    "EVENT_REGISTER_RUN_LEASE_SECONDS": "300",
    "EVENT_REGISTER_RUN_MAX_ATTEMPTS": "3",
    "CHRONOLOGY_LEGACY_EXTRACTOR_RETIRED": "false",
}


@pytest.fixture(scope="module")
def services():
    return yaml.safe_load((PROJECT_ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8"))["services"]


@pytest.mark.parametrize("service", BACKEND_SERVICES)
def test_every_register_setting_reaches_the_service_and_is_off_by_default(services, service):
    environment = services[service]["environment"]
    for name, default in SETTINGS.items():
        assert environment.get(name) == "${%s:-%s}" % (name, default), (service, name)


def test_the_compose_file_passes_every_register_setting_the_application_reads():
    from rbac_backend.core.config import Settings

    read = {name for name in Settings.model_fields if name.startswith("EVENT_REGISTER_")}
    assert read == {name for name in SETTINGS if name.startswith("EVENT_REGISTER_")}


def test_only_the_contract_worker_is_offered_the_register_worker(services):
    offered = {
        name: service["environment"]["START_EVENT_REGISTER_WORKERS"]
        for name, service in services.items()
        if isinstance(service.get("environment"), dict) and "START_EVENT_REGISTER_WORKERS" in service["environment"]
    }
    assert offered == {"contract-worker": "${START_EVENT_REGISTER_WORKERS:-false}"}
    assert services["contract-worker"]["command"] == ["python", "-m", "rbac_backend.worker"]


@pytest.mark.parametrize("enabled", [True, False])
def test_the_worker_process_starts_the_register_worker_only_when_flagged(monkeypatch, enabled):
    import rbac_backend.core.database as database_module
    from rbac_backend import worker
    from rbac_backend.services.event_register import runtime

    calls = []
    database = object()

    async def noop(*args, **kwargs):
        return None

    async def fake_database():
        return database

    async def fake_start(db, settings):
        calls.append(("start", db is database, settings is worker.settings))

    async def fake_stop():
        calls.append(("stop",))

    async def fake_disconnect():
        calls.append(("disconnect",))

    class _SetEvent(asyncio.Event):
        def __init__(self) -> None:
            super().__init__()
            self.set()

    for name in ("connect_database", "start_scheduler", "stop_scheduler"):
        monkeypatch.setattr(worker, name, noop)
    monkeypatch.setattr(worker, "disconnect_database", fake_disconnect)
    monkeypatch.setattr(worker.asyncio, "Event", _SetEvent)
    monkeypatch.setattr(worker, "get_runtime_state", lambda: SimpleNamespace(close=noop))
    monkeypatch.setattr(database_module, "get_database", fake_database)
    monkeypatch.setattr(runtime, "start_event_register_worker", fake_start)
    monkeypatch.setattr(runtime, "stop_event_register_worker", fake_stop)
    monkeypatch.setattr(
        worker,
        "settings",
        SimpleNamespace(
            validate_runtime_configuration=lambda: None,
            START_BACKGROUND_SERVICES=False,
            START_DOCUMENT_EXTRACTION_WORKERS=False,
            START_CONTRACT_QUEUE_WORKERS=False,
            START_DRAFTING_QUEUE_WORKERS=False,
            START_FILING_EXPORT_QUEUE_WORKERS=False,
            START_CONTRACT_REPROJECTION_WORKERS=False,
            START_EVENT_REGISTER_WORKERS=enabled,
        ),
    )

    asyncio.run(worker._run())

    # Stopped before the database is closed: a run in hand must be able to finish or be released.
    expected = [("start", True, True), ("stop",), ("disconnect",)] if enabled else [("disconnect",)]
    assert calls == expected

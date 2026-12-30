import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.core.agent_auth import AgentPrincipal, get_current_agent
from app.core.worker_auth import verify_cloud_tasks_request
from app.main import app


def _agent(*scopes):
    return AgentPrincipal("key-1", "owner-1", "agent", frozenset(scopes))


@pytest.fixture(autouse=True)
def _idle_retention_loop(monkeypatch):
    async def idle():
        await asyncio.sleep(3600)

    monkeypatch.setattr("app.main.retention_loop", idle)
    yield
    app.dependency_overrides.clear()


def test_agent_lists_jobs_with_jobs_read_scope():
    jobs = [{"job_id": "job-1", "status": "completed"}]
    app.dependency_overrides[get_current_agent] = lambda: _agent("jobs:read")
    with patch("app.api.jobs.list_jobs", new_callable=AsyncMock, return_value=jobs) as list_jobs:
        with TestClient(app) as client:
            response = client.get("/api/v1/agent/jobs", headers={"X-Agent-Key": "amvo_agent_test"})

    assert response.status_code == 200
    assert response.json() == {"jobs": jobs}
    list_jobs.assert_awaited_once_with("owner-1")


def test_agent_job_list_requires_jobs_read_scope():
    app.dependency_overrides[get_current_agent] = lambda: _agent("media:read")
    with TestClient(app) as client:
        response = client.get("/api/v1/agent/jobs", headers={"X-Agent-Key": "amvo_agent_test"})

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "AGENT_SCOPE_DENIED"


def test_retention_endpoint_requires_oidc():
    with TestClient(app) as client:
        response = client.post("/api/v1/internal/retention")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "WORKER_AUTH_REQUIRED"


def test_retention_endpoint_runs_cleanup_when_authorized():
    app.dependency_overrides[verify_cloud_tasks_request] = lambda: "worker@example"
    with patch(
        "app.api.retention.run_retention_pass",
        return_value={"deleted_jobs": 1, "deleted_upload_sessions": 1, "deleted_media_assets": 0},
    ):
        with TestClient(app) as client:
            response = client.post("/api/v1/internal/retention", headers={"Authorization": "Bearer token"})

    assert response.status_code == 200
    assert response.json()["deleted_jobs"] == 1
    assert response.json()["deleted_upload_sessions"] == 1


def _settings_store(initial=None):
    store = dict(initial or {})
    client = MagicMock()

    def collection(name):
        coll = MagicMock()

        def document(doc_id):
            ref = MagicMock()
            snap = MagicMock()
            snap.to_dict.side_effect = lambda: dict(store.get(doc_id) or {})
            ref.get.return_value = snap

            def set_doc(data, merge=False):
                current = dict(store.get(doc_id) or {}) if merge else {}
                current.update(data)
                store[doc_id] = current

            ref.set.side_effect = set_doc
            return ref

        coll.document.side_effect = document
        return coll

    client.collection.side_effect = collection
    return client, store


def test_agent_reads_owner_settings_with_settings_read_scope():
    client, _ = _settings_store(
        {
            "owner-1": {"transcription_prompt": "Owner transcript prompt", "summary_prompt": "Owner summary prompt"},
            "owner-2": {"transcription_prompt": "Other user prompt", "summary_prompt": "Other user summary"},
        }
    )
    app.dependency_overrides[get_current_agent] = lambda: _agent("settings:read")
    with patch("app.api.settings.get_firestore_client", return_value=client):
        with TestClient(app) as http:
            response = http.get("/api/v1/agent/settings", headers={"X-Agent-Key": "amvo_agent_test"})

    assert response.status_code == 200
    body = response.json()
    assert body["transcription_prompt"] == "Owner transcript prompt"
    assert body["summary_prompt"] == "Owner summary prompt"
    assert "Other user prompt" not in body.values()
    assert body["default_transcription_prompt"]
    assert body["default_summary_prompt"]


def test_agent_updates_owner_settings_with_settings_write_scope():
    client, store = _settings_store(
        {
            "owner-1": {"transcription_prompt": "old transcript", "summary_prompt": "old summary"},
            "owner-2": {"transcription_prompt": "Other user prompt", "summary_prompt": "Other user summary"},
        }
    )
    app.dependency_overrides[get_current_agent] = lambda: _agent("settings:write")
    with patch("app.api.settings.get_firestore_client", return_value=client):
        with TestClient(app) as http:
            response = http.put(
                "/api/v1/agent/settings",
                headers={"X-Agent-Key": "amvo_agent_test"},
                json={"transcription_prompt": "new transcript", "summary_prompt": "new summary"},
            )

    assert response.status_code == 200
    assert response.json() == {"ok": True, "transcription_prompt": "new transcript", "summary_prompt": "new summary"}
    assert store["owner-1"]["transcription_prompt"] == "new transcript"
    assert store["owner-1"]["summary_prompt"] == "new summary"
    assert store["owner-2"]["transcription_prompt"] == "Other user prompt"


def test_agent_settings_read_requires_settings_read_scope():
    app.dependency_overrides[get_current_agent] = lambda: _agent("jobs:read", "settings:write")
    with TestClient(app) as client:
        response = client.get("/api/v1/agent/settings", headers={"X-Agent-Key": "amvo_agent_test"})

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "AGENT_SCOPE_DENIED"
    assert response.json()["error"]["details"]["required_scope"] == "settings:read"


def test_agent_settings_write_requires_settings_write_scope():
    app.dependency_overrides[get_current_agent] = lambda: _agent("jobs:write", "settings:read")
    with TestClient(app) as client:
        response = client.put(
            "/api/v1/agent/settings",
            headers={"X-Agent-Key": "amvo_agent_test"},
            json={"transcription_prompt": "blocked", "summary_prompt": "blocked"},
        )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "AGENT_SCOPE_DENIED"
    assert response.json()["error"]["details"]["required_scope"] == "settings:write"


def test_existing_keys_without_settings_scope_cannot_access_settings():
    app.dependency_overrides[get_current_agent] = lambda: _agent("media:write", "jobs:write", "jobs:read", "exports:read")
    with TestClient(app) as client:
        read = client.get("/api/v1/agent/settings", headers={"X-Agent-Key": "amvo_agent_test"})
        write = client.put(
            "/api/v1/agent/settings",
            headers={"X-Agent-Key": "amvo_agent_test"},
            json={"transcription_prompt": "blocked", "summary_prompt": "blocked"},
        )

    assert read.status_code == 403
    assert write.status_code == 403
    assert read.json()["error"]["code"] == "AGENT_SCOPE_DENIED"
    assert write.json()["error"]["code"] == "AGENT_SCOPE_DENIED"


def test_agent_webhook_registration_rejects_private_url():
    app.dependency_overrides[get_current_agent] = lambda: _agent("webhooks:write")
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/agent/webhooks",
            headers={"X-Agent-Key": "amvo_agent_test"},
            json={"url": "https://127.0.0.1/hook"},
        )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_WEBHOOK_URL"

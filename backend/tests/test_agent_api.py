import asyncio
from unittest.mock import AsyncMock, patch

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

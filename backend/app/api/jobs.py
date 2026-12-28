"""Job API and internal Cloud Tasks worker callback."""

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel, Field

from app.core.agent_auth import AgentPrincipal, get_current_agent, require_agent_scope
from app.core.artifacts import create_job_artifact_url
from app.core.auth import CurrentUser, get_current_user
from app.core.jobs import cancel_job, create_job, execute_job, get_job, _job_view
from app.core.worker_auth import verify_cloud_tasks_request

router = APIRouter(prefix="/jobs", tags=["jobs"])
agent_router = APIRouter(prefix="/agent/jobs", tags=["agent jobs"])
internal_router = APIRouter(prefix="/internal/jobs", tags=["internal"])


class CreateJobRequest(BaseModel):
    media_id: str = Field(min_length=1, max_length=128)
    job_type: str = Field(default="transcription_analysis", max_length=50)
    language: str | None = Field(default=None, max_length=30)
    analysis_profile: str | None = Field(default=None, max_length=100)


async def _create(owner_uid: str, body: CreateJobRequest, idempotency_key: str | None) -> dict:
    return await create_job(owner_uid, body.media_id, body.job_type, body.language, body.analysis_profile, idempotency_key)


@router.get("")
async def list_browser_jobs(user: CurrentUser = Depends(get_current_user)) -> dict:
    from app.core.firestore import get_firestore_client
    snapshots = get_firestore_client().collection("jobs").where("owner_uid", "==", user.uid).stream()
    items = [_job_view(item.to_dict() or {}) for item in snapshots]
    items.sort(key=lambda item: item.get("created_at", ""), reverse=True)
    return {"jobs": items[:100]}


@router.post("", status_code=201)
async def create_browser_job(
    body: CreateJobRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    return await _create(user.uid, body, idempotency_key)


@router.get("/{job_id}")
async def get_browser_job(job_id: str, user: CurrentUser = Depends(get_current_user)) -> dict:
    return await get_job(user.uid, job_id)


@router.get("/{job_id}/artifacts/{artifact}")
async def browser_job_artifact(
    job_id: str,
    artifact: str,
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    return await create_job_artifact_url(user.uid, job_id, artifact)


@router.post("/{job_id}/cancel")
async def cancel_browser_job(job_id: str, user: CurrentUser = Depends(get_current_user)) -> dict:
    return await cancel_job(user.uid, job_id)


@agent_router.post("", status_code=201)
async def create_agent_job(
    body: CreateJobRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    agent: AgentPrincipal = Depends(get_current_agent),
) -> dict:
    require_agent_scope(agent, "jobs:write")
    return await _create(agent.owner_uid, body, idempotency_key)


@agent_router.get("/{job_id}")
async def get_agent_job(job_id: str, agent: AgentPrincipal = Depends(get_current_agent)) -> dict:
    require_agent_scope(agent, "jobs:read")
    return await get_job(agent.owner_uid, job_id)


@agent_router.get("/{job_id}/artifacts/{artifact}")
async def agent_job_artifact(
    job_id: str,
    artifact: str,
    agent: AgentPrincipal = Depends(get_current_agent),
) -> dict:
    require_agent_scope(agent, "exports:read")
    return await create_job_artifact_url(agent.owner_uid, job_id, artifact)


@agent_router.post("/{job_id}/cancel")
async def cancel_agent_job(job_id: str, agent: AgentPrincipal = Depends(get_current_agent)) -> dict:
    require_agent_scope(agent, "jobs:write")
    return await cancel_job(agent.owner_uid, job_id)


@internal_router.post("/{job_id}/execute")
async def execute_internal_job(job_id: str, _: str = Depends(verify_cloud_tasks_request)) -> dict:
    return await execute_job(job_id)

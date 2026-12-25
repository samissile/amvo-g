"""Media upload and download endpoints."""

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app.core.agent_auth import AgentPrincipal, get_current_agent, require_agent_scope
from app.core.auth import CurrentUser, get_current_user
from app.core.storage import confirm_upload, create_download_url, create_upload_session

router = APIRouter(prefix="/media", tags=["media"])
agent_router = APIRouter(prefix="/agent/media", tags=["agent media"])


class UploadRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    content_type: str = Field(min_length=1, max_length=100)
    size_bytes: int = Field(gt=0)


async def _create_upload(owner_uid: str, body: UploadRequest) -> dict:
    return await create_upload_session(owner_uid, body.filename, body.content_type, body.size_bytes)


@router.post("/uploads", status_code=201)
async def create_browser_upload(body: UploadRequest, user: CurrentUser = Depends(get_current_user)) -> dict:
    return await _create_upload(user.uid, body)


@router.post("/uploads/{session_id}/confirm")
async def confirm_browser_upload(session_id: str, user: CurrentUser = Depends(get_current_user)) -> dict:
    return await confirm_upload(user.uid, session_id)


@router.get("/{media_id}/download")
async def download_browser_media(media_id: str, user: CurrentUser = Depends(get_current_user)) -> dict:
    return await create_download_url(user.uid, media_id)


@agent_router.post("/uploads", status_code=201)
async def create_agent_upload(body: UploadRequest, agent: AgentPrincipal = Depends(get_current_agent)) -> dict:
    require_agent_scope(agent, "media:write")
    return await _create_upload(agent.owner_uid, body)


@agent_router.post("/uploads/{session_id}/confirm")
async def confirm_agent_upload(session_id: str, agent: AgentPrincipal = Depends(get_current_agent)) -> dict:
    require_agent_scope(agent, "media:write")
    return await confirm_upload(agent.owner_uid, session_id)


@agent_router.get("/{media_id}/download")
async def download_agent_media(media_id: str, agent: AgentPrincipal = Depends(get_current_agent)) -> dict:
    require_agent_scope(agent, "media:read")
    return await create_download_url(agent.owner_uid, media_id)

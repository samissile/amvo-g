"""Agent credential management endpoints."""

from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app.core.agent_auth import create_agent_key, list_agent_keys, revoke_agent_key
from app.core.auth import CurrentUser, get_current_user

router = APIRouter(prefix="/agent-keys", tags=["agent credentials"])


class CreateAgentKeyRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    scopes: list[str] = Field(min_length=1, max_length=20)
    expires_at: datetime | None = None


@router.post("", status_code=201)
async def create_key(
    body: CreateAgentKeyRequest,
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    result = await create_agent_key(user.uid, body.name, body.scopes, body.expires_at)
    return {
        "key": result.pop("key"),
        "warning": "Store this key now. It will not be shown again.",
        "credential": result,
    }


@router.get("")
async def list_keys(user: CurrentUser = Depends(get_current_user)) -> dict:
    return {"keys": await list_agent_keys(user.uid)}


@router.delete("/{key_id}", status_code=204)
async def revoke_key(key_id: str, user: CurrentUser = Depends(get_current_user)) -> None:
    await revoke_agent_key(user.uid, key_id)

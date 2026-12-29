"""Agent webhook management endpoints."""

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app.core.agent_auth import AgentPrincipal, get_current_agent, require_agent_scope
from app.core.webhooks import create_webhook, delete_webhook, list_webhooks

router = APIRouter(prefix="/agent/webhooks", tags=["agent webhooks"])


class CreateWebhookRequest(BaseModel):
    url: str = Field(min_length=1, max_length=2000)


@router.post("", status_code=201)
async def register_webhook(body: CreateWebhookRequest, agent: AgentPrincipal = Depends(get_current_agent)) -> dict:
    require_agent_scope(agent, "webhooks:write")
    return await create_webhook(agent.owner_uid, body.url)


@router.get("")
async def list_agent_webhooks(agent: AgentPrincipal = Depends(get_current_agent)) -> dict:
    require_agent_scope(agent, "webhooks:write")
    return {"webhooks": await list_webhooks(agent.owner_uid)}


@router.delete("/{webhook_id}", status_code=204)
async def delete_agent_webhook(webhook_id: str, agent: AgentPrincipal = Depends(get_current_agent)) -> None:
    require_agent_scope(agent, "webhooks:write")
    await delete_webhook(agent.owner_uid, webhook_id)

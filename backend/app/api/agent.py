"""Example agent-authenticated endpoint used to verify the agent boundary."""

from fastapi import APIRouter, Depends

from app.core.agent_auth import AgentPrincipal, get_current_agent, require_agent_scope

router = APIRouter(prefix="/agent", tags=["agents"])


@router.get("/me")
async def agent_me(agent: AgentPrincipal = Depends(get_current_agent)) -> dict:
    return {
        "key_id": agent.key_id,
        "name": agent.name,
        "owner_uid": agent.owner_uid,
        "scopes": sorted(agent.scopes),
    }


@router.get("/media-scope-check")
async def media_scope_check(agent: AgentPrincipal = Depends(get_current_agent)) -> dict:
    require_agent_scope(agent, "media:read")
    return {"authorized": True, "scope": "media:read"}

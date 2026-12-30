"""Per-user prompt settings."""
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from app.core.agent_auth import AgentPrincipal, get_current_agent, require_agent_scope
from app.core.auth import CurrentUser, get_current_user
from app.core.firestore import get_firestore_client

router = APIRouter(prefix="/settings", tags=["settings"])
agent_router = APIRouter(prefix="/agent/settings", tags=["agent settings"])
DEFAULT_TRANSCRIPTION = "Please provide a verbatim transcription of this audio file. Do not add titles, timestamps, or speaker labels unless necessary. If uncertain about a word, keep best-guess phonetic spelling and do not invent facts."
DEFAULT_SUMMARY = "請根據以下演講稿進行分析，並以繁體中文回答：\n1. 回答以下問題並以a, b, c 格式列點(只給答案)：\n   a. 講者是否為安利的領袖？(回答：是/否)\n   b. 講者的名字 (若檔名和演講稿未提及，則回答：未提及)\n   c. 演講的主題 (若檔名和演講稿未提及，則回答：未提及)\n2. 請詳細歸納演講內容。"
class PromptSettings(BaseModel):
    transcription_prompt: str = Field(default="", max_length=4000)
    summary_prompt: str = Field(default="", max_length=8000)


def load_prompt_settings(owner_uid: str) -> dict:
    snap = get_firestore_client().collection("user_settings").document(owner_uid).get()
    value = snap.to_dict() or {}
    return {
        "transcription_prompt": value.get("transcription_prompt", ""),
        "summary_prompt": value.get("summary_prompt", ""),
        "default_transcription_prompt": DEFAULT_TRANSCRIPTION,
        "default_summary_prompt": DEFAULT_SUMMARY,
    }


def save_prompt_settings(owner_uid: str, body: PromptSettings) -> dict:
    get_firestore_client().collection("user_settings").document(owner_uid).set(body.model_dump(), merge=True)
    return {"ok": True, **body.model_dump()}


@router.get("")
async def get_settings(user: CurrentUser = Depends(get_current_user)):
    return load_prompt_settings(user.uid)

@router.put("")
async def save_settings(body: PromptSettings, user: CurrentUser = Depends(get_current_user)):
    return save_prompt_settings(user.uid, body)


@agent_router.get("")
async def get_agent_settings(agent: AgentPrincipal = Depends(get_current_agent)):
    require_agent_scope(agent, "settings:read")
    return load_prompt_settings(agent.owner_uid)


@agent_router.put("")
async def save_agent_settings(body: PromptSettings, agent: AgentPrincipal = Depends(get_current_agent)):
    require_agent_scope(agent, "settings:write")
    return save_prompt_settings(agent.owner_uid, body)

"""Scoped agent API-key creation, storage, and authentication."""

import asyncio
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fastapi import Header
from google.cloud import firestore

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.firestore import get_firestore_client


AGENT_KEY_PREFIX = "amvo_agent_"
AGENT_KEY_COLLECTION = "agent_api_keys"
ALLOWED_SCOPES = frozenset(
    {
        "media:read",
        "media:write",
        "jobs:read",
        "jobs:write",
        "transcripts:read",
        "analysis:write",
        "exports:read",
        "webhooks:write",
    }
)


@dataclass(frozen=True)
class AgentPrincipal:
    key_id: str
    owner_uid: str
    name: str
    scopes: frozenset[str]


def _pepper() -> bytes:
    value = get_settings().agent_api_key_pepper
    if not value:
        raise AppError(
            "AGENT_AUTH_NOT_CONFIGURED",
            "Agent API-key authentication is not configured.",
            status_code=503,
            retryable=False,
        )
    return value.encode("utf-8")


def hash_agent_key(raw_key: str) -> str:
    return hmac.new(_pepper(), raw_key.encode("utf-8"), hashlib.sha256).hexdigest()


def _validate_scopes(scopes: list[str]) -> frozenset[str]:
    normalized = frozenset(scope.strip() for scope in scopes if scope.strip())
    invalid = sorted(normalized - ALLOWED_SCOPES)
    if invalid:
        raise AppError(
            "INVALID_SCOPE",
            "One or more requested scopes are not supported.",
            status_code=400,
            details={"invalid_scopes": invalid, "allowed_scopes": sorted(ALLOWED_SCOPES)},
        )
    if not normalized:
        raise AppError("SCOPE_REQUIRED", "At least one agent scope is required.", status_code=400)
    return normalized


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _serialize_key(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "key_id": doc["key_id"],
        "name": doc["name"],
        "scopes": sorted(doc.get("scopes", [])),
        "created_at": doc["created_at"].isoformat() if doc.get("created_at") else None,
        "expires_at": doc["expires_at"].isoformat() if doc.get("expires_at") else None,
        "revoked_at": doc["revoked_at"].isoformat() if doc.get("revoked_at") else None,
        "last_used_at": doc["last_used_at"].isoformat() if doc.get("last_used_at") else None,
        "key_hint": doc.get("key_hint"),
    }


async def create_agent_key(owner_uid: str, name: str, scopes: list[str], expires_at: datetime | None) -> dict[str, Any]:
    normalized_name = " ".join(name.split())
    if not normalized_name or len(normalized_name) > 80:
        raise AppError("INVALID_KEY_NAME", "Key name must contain 1-80 characters.", status_code=400)
    normalized_scopes = _validate_scopes(scopes)
    if expires_at and expires_at <= _utc_now():
        raise AppError("INVALID_EXPIRATION", "Expiration must be in the future.", status_code=400)

    raw_key = AGENT_KEY_PREFIX + secrets.token_urlsafe(32)
    key_id = secrets.token_urlsafe(16)
    now = _utc_now()
    document = {
        "key_id": key_id,
        "owner_uid": owner_uid,
        "name": normalized_name,
        "scopes": list(normalized_scopes),
        "key_hash": hash_agent_key(raw_key),
        "key_hint": raw_key[-6:],
        "created_at": now,
        "expires_at": expires_at,
        "revoked_at": None,
        "last_used_at": None,
    }

    client = get_firestore_client()
    await asyncio.to_thread(client.collection(AGENT_KEY_COLLECTION).document(document["key_hash"]).set, document)
    return {"key": raw_key, **_serialize_key(document)}


async def list_agent_keys(owner_uid: str) -> list[dict[str, Any]]:
    client = get_firestore_client()

    def read() -> list[dict[str, Any]]:
        return [doc.to_dict() for doc in client.collection(AGENT_KEY_COLLECTION).where("owner_uid", "==", owner_uid).stream()]

    documents = await asyncio.to_thread(read)
    return [_serialize_key(document) for document in documents]


async def revoke_agent_key(owner_uid: str, key_id: str) -> None:
    client = get_firestore_client()

    def find_and_revoke() -> bool:
        documents = client.collection(AGENT_KEY_COLLECTION).where("key_id", "==", key_id).where("owner_uid", "==", owner_uid).limit(1).stream()
        for document in documents:
            document.reference.update({"revoked_at": _utc_now()})
            return True
        return False

    found = await asyncio.to_thread(find_and_revoke)
    if not found:
        raise AppError("AGENT_KEY_NOT_FOUND", "Agent API key was not found.", status_code=404)


async def get_current_agent(x_agent_key: str | None = Header(default=None)) -> AgentPrincipal:
    if not x_agent_key or not x_agent_key.startswith(AGENT_KEY_PREFIX):
        raise AppError("AGENT_AUTH_REQUIRED", "A valid X-Agent-Key header is required.", status_code=401)

    key_hash = hash_agent_key(x_agent_key)
    client = get_firestore_client()
    snapshot = await asyncio.to_thread(client.collection(AGENT_KEY_COLLECTION).document(key_hash).get)
    if not snapshot.exists:
        raise AppError("AGENT_KEY_INVALID", "The agent API key is invalid.", status_code=401)

    document = snapshot.to_dict() or {}
    now = _utc_now()
    if document.get("revoked_at"):
        raise AppError("AGENT_KEY_REVOKED", "The agent API key has been revoked.", status_code=401)
    if document.get("expires_at") and document["expires_at"] <= now:
        raise AppError("AGENT_KEY_EXPIRED", "The agent API key has expired.", status_code=401)

    # Do not make last-used tracking part of the authentication critical path.
    try:
        await asyncio.to_thread(snapshot.reference.update, {"last_used_at": now})
    except Exception:
        pass

    return AgentPrincipal(
        key_id=document["key_id"],
        owner_uid=document["owner_uid"],
        name=document["name"],
        scopes=frozenset(document.get("scopes", [])),
    )


def require_agent_scope(agent: AgentPrincipal, scope: str) -> AgentPrincipal:
    if scope not in agent.scopes:
        raise AppError(
            "AGENT_SCOPE_DENIED",
            "The agent API key does not have the required scope.",
            status_code=403,
            details={"required_scope": scope},
        )
    return agent

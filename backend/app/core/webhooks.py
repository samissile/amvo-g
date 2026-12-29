"""Agent webhook registration, URL guards, and terminal-job delivery."""

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import socket
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from uuid import uuid4

from app.core.errors import AppError
from app.core.firestore import get_firestore_client

logger = logging.getLogger(__name__)

WEBHOOK_COLLECTION = "agent_webhooks"
SIGNATURE_HEADER = "X-AMVO-Signature"
MAX_WEBHOOKS_PER_OWNER = 10
DELIVERY_TIMEOUT_SECONDS = 5
_BLOCKED_HOSTS = frozenset({"localhost", "localhost.localdomain", "metadata.google.internal"})


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _serialize(document: dict[str, Any], *, include_secret: bool = False) -> dict[str, Any]:
    payload = {
        "webhook_id": document["webhook_id"],
        "url": document["url"],
        "created_at": document["created_at"].isoformat() if document.get("created_at") else None,
    }
    if include_secret:
        payload["secret"] = document["secret"]
        payload["signature_header"] = SIGNATURE_HEADER
    return payload


def _is_blocked_ip(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_webhook_url(url: str) -> str:
    parsed = urlparse(url.strip())
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise AppError("INVALID_WEBHOOK_URL", "Webhook URLs must be HTTPS and must not include credentials.", 400)
    hostname = parsed.hostname.rstrip(".").lower()
    if hostname in _BLOCKED_HOSTS or hostname.endswith(".localhost") or hostname.endswith(".local"):
        raise AppError("INVALID_WEBHOOK_URL", "Webhook URLs cannot target localhost or private hosts.", 400)
    try:
        literal = ipaddress.ip_address(hostname)
    except ValueError:
        literal = None
    if literal is not None:
        if _is_blocked_ip(str(literal)):
            raise AppError("INVALID_WEBHOOK_URL", "Webhook URLs cannot target localhost or private hosts.", 400)
        return parsed.geturl()
    try:
        resolved = socket.getaddrinfo(hostname, parsed.port or 443, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise AppError("INVALID_WEBHOOK_URL", "The webhook host could not be resolved.", 400) from exc
    if not resolved:
        raise AppError("INVALID_WEBHOOK_URL", "The webhook host could not be resolved.", 400)
    for entry in resolved:
        address = entry[4][0]
        if _is_blocked_ip(address):
            raise AppError("INVALID_WEBHOOK_URL", "Webhook URLs cannot target localhost or private hosts.", 400)
    return parsed.geturl()


def sign_webhook_body(secret: str, body: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


async def create_webhook(owner_uid: str, url: str) -> dict[str, Any]:
    normalized = validate_webhook_url(url)
    client = get_firestore_client()

    def persist() -> dict[str, Any]:
        existing = list(client.collection(WEBHOOK_COLLECTION).where("owner_uid", "==", owner_uid).stream())
        if len(existing) >= MAX_WEBHOOKS_PER_OWNER:
            raise AppError("WEBHOOK_LIMIT", "This account already has the maximum number of webhooks.", 400)
        document = {
            "webhook_id": uuid4().hex,
            "owner_uid": owner_uid,
            "url": normalized,
            "secret": secrets.token_urlsafe(32),
            "created_at": _now(),
        }
        client.collection(WEBHOOK_COLLECTION).document(document["webhook_id"]).set(document)
        return document

    document = await asyncio.to_thread(persist)
    return _serialize(document, include_secret=True)


async def list_webhooks(owner_uid: str) -> list[dict[str, Any]]:
    client = get_firestore_client()

    def read() -> list[dict[str, Any]]:
        return [doc.to_dict() or {} for doc in client.collection(WEBHOOK_COLLECTION).where("owner_uid", "==", owner_uid).stream()]

    documents = await asyncio.to_thread(read)
    return [_serialize(document) for document in documents]


async def delete_webhook(owner_uid: str, webhook_id: str) -> None:
    client = get_firestore_client()
    snapshot = await asyncio.to_thread(client.collection(WEBHOOK_COLLECTION).document(webhook_id).get)
    document = snapshot.to_dict() or {}
    if not snapshot.exists or document.get("owner_uid") != owner_uid:
        raise AppError("WEBHOOK_NOT_FOUND", "The webhook was not found.", 404)
    await asyncio.to_thread(snapshot.reference.delete)


def _post_webhook(url: str, body: bytes, signature: str) -> None:
    request = Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            SIGNATURE_HEADER: signature,
            "User-Agent": "AMVO-Webhook/0.1",
        },
    )
    with urlopen(request, timeout=DELIVERY_TIMEOUT_SECONDS) as response:
        response.read()


async def deliver_job_webhooks(owner_uid: str, job_id: str, status: str) -> None:
    try:
        client = get_firestore_client()
        documents = await asyncio.to_thread(
            lambda: [doc.to_dict() or {} for doc in client.collection(WEBHOOK_COLLECTION).where("owner_uid", "==", owner_uid).stream()]
        )
        payload = {"job_id": job_id, "status": status, "timestamp": _now().isoformat()}
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        for document in documents:
            url = document.get("url")
            secret = document.get("secret")
            if not url or not secret:
                continue
            try:
                validate_webhook_url(url)
                signature = sign_webhook_body(secret, body)
                await asyncio.to_thread(_post_webhook, url, body, signature)
            except Exception:
                logger.exception("Webhook delivery failed job_id=%s webhook_id=%s", job_id, document.get("webhook_id"))
    except Exception:
        logger.exception("Webhook delivery pass failed job_id=%s", job_id)


def schedule_job_webhooks(owner_uid: str | None, job_id: str | None, status: str | None) -> None:
    if not owner_uid or not job_id or not status:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop.create_task(deliver_job_webhooks(owner_uid, job_id, status))

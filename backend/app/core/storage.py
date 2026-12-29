"""Private Cloud Storage upload and download services."""

import asyncio
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from unicodedata import category
from uuid import uuid4

import google.auth
from google.auth.transport.requests import Request
from google.cloud import storage

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.firestore import get_firestore_client


UPLOAD_SESSION_COLLECTION = "upload_sessions"
MEDIA_COLLECTION = "media_assets"
CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024
ALLOWED_CONTENT_TYPES = frozenset(
    {
        "audio/mpeg",
        "audio/mp4",
        "audio/wav",
        "audio/x-wav",
        "audio/aac",
        "audio/flac",
        "audio/ogg",
        "audio/opus",
        "audio/webm",
        "video/mp4",
        "video/webm",
        "video/quicktime",
        "video/x-matroska",
    }
)
_SAFE_FILENAME = re.compile(r"[^A-Za-z0-9._-]+")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _bucket() -> storage.Bucket:
    bucket_name = get_settings().storage_bucket
    if not bucket_name:
        raise AppError("STORAGE_NOT_CONFIGURED", "Cloud Storage is not configured.", 503)
    credentials, project = google.auth.default(scopes=[CLOUD_PLATFORM_SCOPE])
    client = storage.Client(project=get_settings().firebase_project_id or project, credentials=credentials)
    return client.bucket(bucket_name)


def _filename_basename(filename: str) -> str:
    return filename.replace("\\", "/").rsplit("/", 1)[-1]


def _safe_filename(filename: str) -> str:
    name = _filename_basename(filename).strip()
    name = _SAFE_FILENAME.sub("_", name)[:160]
    return name or "media-upload"


def _display_filename(filename: str, safe_name: str) -> str:
    name = "".join(char for char in _filename_basename(filename) if category(char) not in {"Cc", "Cs", "Zl", "Zp"})
    return name.strip()[:255].rstrip() or safe_name


def _validate_upload_request(filename: str, content_type: str, size_bytes: int) -> tuple[str, str]:
    safe_name = _safe_filename(filename)
    content_type = content_type.strip().lower()
    if content_type in {"audio/x-m4a", "audio/m4a"}:
        content_type = "audio/mp4"
    if content_type not in ALLOWED_CONTENT_TYPES:
        raise AppError(
            "UNSUPPORTED_MEDIA_TYPE",
            "The media content type is not supported.",
            415,
            details={"content_type": content_type, "allowed_content_types": sorted(ALLOWED_CONTENT_TYPES)},
        )
    if size_bytes <= 0 or size_bytes > MAX_UPLOAD_BYTES:
        raise AppError(
            "MEDIA_TOO_LARGE",
            "The media size must be between 1 byte and 2 GiB.",
            413,
            details={"max_bytes": MAX_UPLOAD_BYTES},
        )
    return safe_name, content_type


def _signed_url(
    blob: storage.Blob,
    method: str,
    content_type: str | None = None,
    headers: dict[str, str] | None = None,
) -> str:
    kwargs: dict[str, Any] = {
        "version": "v4",
        "expiration": timedelta(minutes=15),
        "method": method,
    }
    if content_type:
        kwargs["content_type"] = content_type
    if headers:
        kwargs["headers"] = headers
    try:
        # Providing both an access token and signer email uses IAM signBlob, not a local key.
        credentials, _ = google.auth.default(scopes=[CLOUD_PLATFORM_SCOPE])
        credentials.refresh(Request())
        return blob.generate_signed_url(
            service_account_email=get_settings().signing_service_account_email,
            access_token=credentials.token,
            **kwargs,
        )
    except Exception as exc:
        raise AppError(
            "STORAGE_SIGNING_FAILED",
            "Cloud Storage could not create a signed URL.",
            503,
            retryable=True,
        ) from exc


async def create_upload_session(owner_uid: str, filename: str, content_type: str, size_bytes: int) -> dict[str, Any]:
    safe_name, normalized_type = _validate_upload_request(filename, content_type, size_bytes)
    session_id = uuid4().hex
    object_name = f"users/{owner_uid}/uploads/{session_id}/{safe_name}"
    blob = _bucket().blob(object_name)
    expires_at = _now() + timedelta(minutes=15)
    document = {
        "session_id": session_id,
        "owner_uid": owner_uid,
        "object_name": object_name,
        "filename": _display_filename(filename, safe_name),
        "content_type": normalized_type,
        "size_bytes": size_bytes,
        "status": "issued",
        "created_at": _now(),
        "expires_at": expires_at,
    }
    client = get_firestore_client()
    await asyncio.to_thread(client.collection(UPLOAD_SESSION_COLLECTION).document(session_id).set, document)
    upload_headers = {
        "Content-Type": normalized_type,
        "x-goog-content-length-range": f"1,{size_bytes}",
    }
    return {
        "session_id": session_id,
        "object_name": object_name,
        "upload_url": _signed_url(
            blob,
            "PUT",
            normalized_type,
            headers={"x-goog-content-length-range": upload_headers["x-goog-content-length-range"]},
        ),
        "method": "PUT",
        "headers": upload_headers,
        "expires_at": expires_at.isoformat(),
        "max_bytes": MAX_UPLOAD_BYTES,
    }


async def confirm_upload(owner_uid: str, session_id: str) -> dict[str, Any]:
    client = get_firestore_client()
    snapshot = await asyncio.to_thread(client.collection(UPLOAD_SESSION_COLLECTION).document(session_id).get)
    if not snapshot.exists:
        raise AppError("UPLOAD_SESSION_NOT_FOUND", "The upload session was not found.", 404)
    session = snapshot.to_dict() or {}
    if session.get("owner_uid") != owner_uid:
        raise AppError("UPLOAD_SESSION_NOT_FOUND", "The upload session was not found.", 404)
    if session.get("status") == "confirmed":
        media_snapshot = await asyncio.to_thread(client.collection(MEDIA_COLLECTION).document(session_id).get)
        return media_snapshot.to_dict() or {"media_id": session_id, "status": "confirmed"}
    if session.get("expires_at") and session["expires_at"] < _now():
        raise AppError("UPLOAD_SESSION_EXPIRED", "The upload session has expired.", 410)

    blob = _bucket().blob(session["object_name"])
    try:
        await asyncio.to_thread(blob.reload)
    except Exception as exc:
        raise AppError("UPLOAD_NOT_FOUND", "The uploaded object was not found.", 400) from exc

    actual_size = int(blob.size or 0)
    actual_type = (blob.content_type or "").lower()
    if actual_size != int(session["size_bytes"]):
        raise AppError("UPLOAD_SIZE_MISMATCH", "The uploaded object size does not match the declared size.", 400)
    if actual_type != session["content_type"]:
        raise AppError("UPLOAD_TYPE_MISMATCH", "The uploaded object content type does not match the declared type.", 400)

    media = {
        "media_id": session_id,
        "owner_uid": owner_uid,
        "object_name": session["object_name"],
        "filename": session["filename"],
        "content_type": actual_type,
        "size_bytes": actual_size,
        "status": "ready",
        "created_at": _now(),
        "updated_at": _now(),
    }
    batch = client.batch()
    batch.set(client.collection(MEDIA_COLLECTION).document(session_id), media)
    batch.update(snapshot.reference, {"status": "confirmed", "confirmed_at": _now()})
    await asyncio.to_thread(batch.commit)
    return media


async def create_object_download_url(object_name: str) -> str:
    if not object_name or ".." in object_name.split("/"):
        raise AppError("ARTIFACT_NOT_FOUND", "The requested artifact was not found.", 404)
    return await asyncio.to_thread(_signed_url, _bucket().blob(object_name), "GET")


async def create_download_url(owner_uid: str, media_id: str) -> dict[str, str]:
    client = get_firestore_client()
    snapshot = await asyncio.to_thread(client.collection(MEDIA_COLLECTION).document(media_id).get)
    if not snapshot.exists:
        raise AppError("MEDIA_NOT_FOUND", "The media asset was not found.", 404)
    media = snapshot.to_dict() or {}
    if media.get("owner_uid") != owner_uid:
        raise AppError("MEDIA_NOT_FOUND", "The media asset was not found.", 404)
    url = _signed_url(_bucket().blob(media["object_name"]), "GET")
    return {"media_id": media_id, "download_url": url, "expires_in_seconds": "900"}

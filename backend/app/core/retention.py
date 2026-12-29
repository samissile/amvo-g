"""Seven-day job retention and abandoned-upload cleanup."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from google.cloud import storage

from app.core.config import get_settings
from app.core.firestore import get_firestore_client
from app.core.storage import MEDIA_COLLECTION, UPLOAD_SESSION_COLLECTION

logger = logging.getLogger(__name__)

RETENTION_DAYS = 7
JOB_COLLECTION = "jobs"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return None


def _bucket():
    settings = get_settings()
    if not settings.storage_bucket:
        return None
    return storage.Client(project=settings.firebase_project_id).bucket(settings.storage_bucket)


def _delete_blob(bucket, object_name: str | None) -> None:
    if not bucket or not object_name:
        return
    try:
        bucket.blob(object_name).delete()
    except Exception as exc:
        logger.info("Storage object already absent or not deletable (%s): %s", type(exc).__name__, object_name)


def _delete_prefix(bucket, prefix: str) -> None:
    if not bucket:
        return
    for blob in bucket.list_blobs(prefix=prefix):
        try:
            blob.delete()
        except Exception:
            logger.exception("Could not delete expired artifact %s", blob.name)


def _query_before(db, collection: str, field: str, cutoff: datetime):
    """Prefer a range query; fall back to a full stream if the query is unavailable."""
    try:
        return list(db.collection(collection).where(field, "<", cutoff).stream())
    except Exception:
        logger.exception("Range query on %s.%s failed; streaming the collection", collection, field)
        matches = []
        for snap in db.collection(collection).stream():
            value = _as_datetime((snap.to_dict() or {}).get(field))
            if value and value < cutoff:
                matches.append(snap)
        return matches


def _media_needed_by_remaining_job(db, media_id: str, deleting_job_ids: set[str]) -> bool:
    for item in db.collection(JOB_COLLECTION).where("media_id", "==", media_id).stream():
        if item.id not in deleting_job_ids:
            return True
    return False


def _cleanup_expired_jobs(db, bucket, cutoff: datetime) -> tuple[int, set[str]]:
    removed = 0
    deleting_ids: set[str] = set()
    expired = _query_before(db, JOB_COLLECTION, "created_at", cutoff)
    deleting_ids = {snap.id for snap in expired}
    for snap in expired:
        job = snap.to_dict() or {}
        owner, job_id = job.get("owner_uid"), job.get("job_id", snap.id)
        if owner:
            _delete_prefix(bucket, f"users/{owner}/jobs/{job_id}/")
        media_id = job.get("media_id")
        if media_id and not _media_needed_by_remaining_job(db, media_id, deleting_ids):
            media_ref = db.collection(MEDIA_COLLECTION).document(media_id)
            media_snap = media_ref.get()
            if media_snap.exists:
                media = media_snap.to_dict() or {}
                _delete_blob(bucket, media.get("object_name"))
                media_ref.delete()
        snap.reference.delete()
        removed += 1
    return removed, deleting_ids


def _session_is_abandoned(session: dict[str, Any], now: datetime, cutoff: datetime) -> bool:
    status = session.get("status")
    expires_at = _as_datetime(session.get("expires_at"))
    created_at = _as_datetime(session.get("created_at"))
    if status != "confirmed":
        if expires_at and expires_at < now:
            return True
        if created_at and created_at < cutoff:
            return True
        return False
    return bool(created_at and created_at < cutoff)


def _cleanup_upload_sessions(db, bucket, now: datetime, cutoff: datetime) -> int:
    removed = 0
    candidates = []
    seen: set[str] = set()
    for snap in _query_before(db, UPLOAD_SESSION_COLLECTION, "expires_at", now):
        candidates.append(snap)
        seen.add(snap.id)
    for snap in _query_before(db, UPLOAD_SESSION_COLLECTION, "created_at", cutoff):
        if snap.id not in seen:
            candidates.append(snap)
    for snap in candidates:
        session = snap.to_dict() or {}
        if not _session_is_abandoned(session, now, cutoff):
            continue
        session_id = session.get("session_id", snap.id)
        object_name = session.get("object_name")
        media_snap = db.collection(MEDIA_COLLECTION).document(session_id).get()
        media_exists = media_snap.exists
        if session.get("status") != "confirmed" and not media_exists:
            _delete_blob(bucket, object_name)
        elif media_exists and not _media_needed_by_remaining_job(db, session_id, set()):
            media = media_snap.to_dict() or {}
            created = _as_datetime(media.get("created_at"))
            if created and created < cutoff:
                _delete_blob(bucket, media.get("object_name") or object_name)
                media_snap.reference.delete()
        snap.reference.delete()
        removed += 1
    return removed


def _cleanup_orphaned_media(db, bucket, cutoff: datetime) -> int:
    removed = 0
    for snap in _query_before(db, MEDIA_COLLECTION, "created_at", cutoff):
        media = snap.to_dict() or {}
        media_id = media.get("media_id", snap.id)
        if _media_needed_by_remaining_job(db, media_id, set()):
            continue
        _delete_blob(bucket, media.get("object_name"))
        snap.reference.delete()
        removed += 1
    return removed


def run_retention_pass() -> dict[str, int]:
    now = _now()
    cutoff = now - timedelta(days=RETENTION_DAYS)
    db = get_firestore_client()
    bucket = _bucket()
    deleted_jobs, _ = _cleanup_expired_jobs(db, bucket, cutoff)
    deleted_sessions = _cleanup_upload_sessions(db, bucket, now, cutoff)
    deleted_media = _cleanup_orphaned_media(db, bucket, cutoff)
    return {
        "deleted_jobs": deleted_jobs,
        "deleted_upload_sessions": deleted_sessions,
        "deleted_media_assets": deleted_media,
    }


def _cleanup_expired() -> int:
    result = run_retention_pass()
    return result["deleted_jobs"]


async def retention_loop() -> None:
    while True:
        try:
            result = await asyncio.to_thread(run_retention_pass)
            if any(result.values()):
                logger.info(
                    "Retention pass deleted jobs=%d upload_sessions=%d media_assets=%d",
                    result["deleted_jobs"],
                    result["deleted_upload_sessions"],
                    result["deleted_media_assets"],
                )
        except Exception:
            logger.exception("Retention pass failed")
        await asyncio.sleep(86400)

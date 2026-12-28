"""Best-effort seven-day retention for jobs and their Cloud Storage objects."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from google.cloud import storage
from app.core.config import get_settings
from app.core.firestore import get_firestore_client

logger = logging.getLogger(__name__)


def _cleanup_expired() -> int:
    settings = get_settings()
    cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    db = get_firestore_client()
    bucket_name = settings.storage_bucket
    bucket = storage.Client(project=settings.firebase_project_id).bucket(bucket_name) if bucket_name else None
    removed = 0
    for snap in db.collection("jobs").stream():
        job = snap.to_dict() or {}
        created = job.get("created_at")
        if not isinstance(created, datetime):
            continue
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        if created >= cutoff:
            continue
        owner, job_id = job.get("owner_uid"), job.get("job_id", snap.id)
        if bucket and owner:
            prefix = f"users/{owner}/jobs/{job_id}/"
            for blob in bucket.list_blobs(prefix=prefix):
                try:
                    blob.delete()
                except Exception:
                    logger.exception("Could not delete expired artifact %s", blob.name)
        if media_id:
            other_jobs = list(db.collection("jobs").where("media_id", "==", media_id).limit(2).stream())
            shared = any(item.id != snap.id for item in other_jobs)
            if not shared:
                media_ref = db.collection("media_assets").document(media_id)
                media_snap = media_ref.get()
                if media_snap.exists:
                    media = media_snap.to_dict() or {}
                    if bucket and media.get("object_name"):
                        try:
                            bucket.blob(media["object_name"]).delete()
                        except Exception as exc:
                            logger.info("Upload object already absent or not deletable (%s)", type(exc).__name__)
                    media_ref.delete()
        snap.reference.delete()
        removed += 1
    return removed


async def retention_loop() -> None:
    while True:
        try:
            count = await asyncio.to_thread(_cleanup_expired)
            if count:
                logger.info("Seven-day retention deleted %d expired jobs", count)
        except Exception:
            logger.exception("Seven-day job retention pass failed")
        await asyncio.sleep(3600)

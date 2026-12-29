"""Durable Firestore jobs and Cloud Tasks dispatch."""

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from google.cloud import tasks_v2, firestore
from google.protobuf import duration_pb2
from app.core.firestore import get_firestore_client
from app.core.config import get_settings
from app.core.errors import AppError
from app.core.media_processing import process_job_media


JOB_COLLECTION = "jobs"
IDEMPOTENCY_COLLECTION = "idempotency_keys"
TERMINAL_STATES = frozenset({"completed", "partially_completed", "failed", "cancelled"})
ACTIVE_PROCESSING_STATES = frozenset({"processing", "transcribing", "analyzing"})
ALLOWED_JOB_TYPES = frozenset({"transcription", "transcription_analysis"})
LEASE_SECONDS = 180
HEARTBEAT_INTERVAL_SECONDS = 30
# Cloud Run request timeout is 15 minutes; keep the task deadline slightly longer.
TASK_DISPATCH_DEADLINE_SECONDS = 930
logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return None


def _lease_is_active(document: dict[str, Any], now: datetime | None = None) -> bool:
    expires = _as_datetime(document.get("lease_expires_at"))
    return bool(expires and expires > (now or _now()))


def _lease_fields(lease_id: str, now: datetime | None = None) -> dict[str, Any]:
    stamped = now or _now()
    return {
        "lease_id": lease_id,
        "lease_expires_at": stamped + timedelta(seconds=LEASE_SECONDS),
        "heartbeat_at": stamped,
    }


def _clear_lease_fields() -> dict[str, Any]:
    return {"lease_id": None, "lease_expires_at": None, "heartbeat_at": None}


def _conditional_update(reference, updates: dict[str, Any], *, allowed_terminal: bool = False) -> dict[str, Any]:
    """Atomically update a job unless it has already been cancelled/terminated."""
    client = get_firestore_client()
    transaction = client.transaction()

    @firestore.transactional
    def apply(transaction):
        snapshot = reference.get(transaction=transaction)
        current = snapshot.to_dict() or {}
        if not snapshot.exists or current.get("status") == "cancelled":
            return current
        if current.get("status") in TERMINAL_STATES and not allowed_terminal:
            return current
        transaction.update(reference, updates)
        return {**current, **updates}

    return apply(transaction)


def _claim_job(reference) -> dict[str, Any]:
    """Claim a job for this worker unless another attempt still holds a live lease."""
    client = get_firestore_client()
    transaction = client.transaction()
    lease_id = uuid4().hex

    @firestore.transactional
    def apply(transaction):
        snapshot = reference.get(transaction=transaction)
        if not snapshot.exists:
            return {"_missing": True}
        current = snapshot.to_dict() or {}
        status = current.get("status")
        if status == "cancelled" or status in TERMINAL_STATES:
            return current
        now = _now()
        if status in ACTIVE_PROCESSING_STATES and _lease_is_active(current, now):
            return {**current, "_already_running": True}
        resume = bool(current.get("normalized_object_name") and current.get("duration_seconds"))
        progress = current.get("progress") if resume and current.get("progress") else (25 if resume else 5)
        updates = {
            "status": "transcribing" if resume else "processing",
            "step": "transcribing" if resume else "preparing_media",
            "progress": progress,
            "updated_at": now,
            **_lease_fields(lease_id, now),
        }
        if not current.get("started_at"):
            updates["started_at"] = now
        transaction.update(reference, updates)
        return {**current, **updates, "_lease_id": lease_id}

    return apply(transaction)


def refresh_job_lease(job_id: str, lease_id: str) -> bool:
    """Extend the active worker lease. Returns False if this attempt no longer owns the job."""
    client = get_firestore_client()
    reference = client.collection(JOB_COLLECTION).document(job_id)
    transaction = client.transaction()

    @firestore.transactional
    def apply(transaction):
        snapshot = reference.get(transaction=transaction)
        current = snapshot.to_dict() or {}
        if not snapshot.exists or current.get("status") in TERMINAL_STATES:
            return False
        if current.get("lease_id") != lease_id:
            return False
        now = _now()
        transaction.update(reference, {**_lease_fields(lease_id, now), "updated_at": now})
        return True

    return apply(transaction)


def _settings_value(name: str) -> str:
    value = getattr(get_settings(), name)
    if not value:
        raise AppError("QUEUE_NOT_CONFIGURED", "Cloud Tasks is not configured.", 503)
    return value


def _validate_job_request(media_id: str, job_type: str, analysis_profile: str | None) -> None:
    if not media_id or len(media_id) > 128:
        raise AppError("INVALID_MEDIA_ID", "A valid media ID is required.", 400)
    if job_type not in ALLOWED_JOB_TYPES:
        raise AppError("INVALID_JOB_TYPE", "The requested job type is not supported.", 400)
    if analysis_profile and len(analysis_profile) > 100:
        raise AppError("INVALID_ANALYSIS_PROFILE", "The analysis profile is too long.", 400)


def _job_view(document: dict[str, Any]) -> dict[str, Any]:
    result = dict(document)
    for key in ("created_at", "updated_at", "started_at", "completed_at"):
        if result.get(key):
            result[key] = result[key].isoformat()
    for key in (
        "owner_uid",
        "idempotency_key",
        "transcription_prompt",
        "summary_prompt",
        "lease_id",
        "lease_expires_at",
        "heartbeat_at",
        "_lease_id",
        "_already_running",
        "_missing",
    ):
        result.pop(key, None)
    return result


def _find_media(client, owner_uid: str, media_id: str) -> dict[str, Any] | None:
    snapshot = client.collection("media_assets").document(media_id).get()
    if not snapshot.exists:
        return None
    media = snapshot.to_dict() or {}
    return media if media.get("owner_uid") == owner_uid and media.get("status") == "ready" else None


async def create_job(
    owner_uid: str,
    media_id: str,
    job_type: str,
    language: str | None,
    analysis_profile: str | None,
    idempotency_key: str | None,
) -> dict[str, Any]:
    _validate_job_request(media_id, job_type, analysis_profile)
    if idempotency_key and len(idempotency_key) > 200:
        raise AppError("INVALID_IDEMPOTENCY_KEY", "The idempotency key is too long.", 400)

    client = get_firestore_client()
    now = _now()

    from app.api.settings import DEFAULT_TRANSCRIPTION, DEFAULT_SUMMARY
    prefs = client.collection("user_settings").document(owner_uid).get().to_dict() or {}
    user_prompts = {"transcription_prompt": prefs.get("transcription_prompt") or DEFAULT_TRANSCRIPTION, "summary_prompt": prefs.get("summary_prompt") or DEFAULT_SUMMARY}

    def persist() -> dict[str, Any]:
        if idempotency_key:
            idem_id = f"{owner_uid}:{idempotency_key}"
            idem_ref = client.collection(IDEMPOTENCY_COLLECTION).document(idem_id)
            idem_snapshot = idem_ref.get()
            if idem_snapshot.exists:
                existing_job_id = (idem_snapshot.to_dict() or {}).get("job_id")
                if existing_job_id:
                    existing = client.collection(JOB_COLLECTION).document(existing_job_id).get()
                    if existing.exists:
                        return {**(existing.to_dict() or {}), "_existing": True}

        media = _find_media(client, owner_uid, media_id)
        if not media:
            raise AppError("MEDIA_NOT_FOUND", "A ready media asset owned by the caller is required.", 404)

        job_id = uuid4().hex
        document = {
            "job_id": job_id,
            "owner_uid": owner_uid,
            "media_id": media_id,
            "filename": media.get("filename"),
            "size_bytes": media.get("size_bytes"),
            "job_type": job_type,
            "language": language,
            "analysis_profile": analysis_profile,
            **user_prompts,
            "status": "queued",
            "step": "queued",
            "progress": 0,
            "retry_count": 0,
            "error_code": None,
            "error_message": None,
            "created_at": now,
            "updated_at": now,
            "started_at": None,
            "completed_at": None,
            "idempotency_key": idempotency_key,
        }
        batch = client.batch()
        batch.set(client.collection(JOB_COLLECTION).document(job_id), document)
        if idempotency_key:
            batch.set(
                client.collection(IDEMPOTENCY_COLLECTION).document(f"{owner_uid}:{idempotency_key}"),
                {"owner_uid": owner_uid, "job_id": job_id, "created_at": now},
            )
        batch.commit()
        return document

    document = await asyncio.to_thread(persist)
    if document.pop("_existing", False):
        return _job_view(document)
    if document.get("status") != "queued" or document.get("dispatched_at"):
        return _job_view(document)

    try:
        await enqueue_job(document["job_id"])
        current = await asyncio.to_thread(_conditional_update, client.collection(JOB_COLLECTION).document(document["job_id"]), {"status": "dispatched", "step": "waiting_for_worker", "dispatched_at": _now(), "updated_at": _now()})
        document.update(current)
    except AppError:
        await asyncio.to_thread(_conditional_update, client.collection(JOB_COLLECTION).document(document["job_id"]), {"status": "failed", "step": "failed", "error_code": "QUEUE_DISPATCH_FAILED", "error_message": "The job could not be queued.", "completed_at": _now(), "updated_at": _now()})
        latest = await get_job_document(owner_uid, document["job_id"])
        if latest.get("status") == "cancelled":
            return _job_view(latest)
        from app.core.webhooks import schedule_job_webhooks
        schedule_job_webhooks(owner_uid, document["job_id"], "failed")
        raise
    return _job_view(document)


async def enqueue_job(job_id: str) -> None:
    project = _settings_value("firebase_project_id")
    location = _settings_value("tasks_location")
    queue = _settings_value("tasks_queue")
    target_url = _settings_value("worker_service_url")
    service_account = _settings_value("worker_service_account_email")
    client = tasks_v2.CloudTasksClient()
    parent = client.queue_path(project, location, queue)
    payload = json.dumps({"job_id": job_id}).encode("utf-8")
    deadline = duration_pb2.Duration()
    deadline.FromSeconds(TASK_DISPATCH_DEADLINE_SECONDS)
    task = {
        "http_request": {
            "http_method": tasks_v2.HttpMethod.POST,
            "url": f"{target_url.rstrip('/')}{get_settings().api_prefix}/internal/jobs/{job_id}/execute",
            "headers": {"Content-Type": "application/json"},
            "body": payload,
            "oidc_token": {"service_account_email": service_account, "audience": target_url},
        },
        "dispatch_deadline": deadline,
    }
    try:
        await asyncio.to_thread(client.create_task, request={"parent": parent, "task": task})
    except Exception as exc:
        raise AppError("QUEUE_DISPATCH_FAILED", "Cloud Tasks could not accept the job.", 503, retryable=True) from exc


async def get_job_document(owner_uid: str, job_id: str) -> dict[str, Any]:
    snapshot = await asyncio.to_thread(get_firestore_client().collection(JOB_COLLECTION).document(job_id).get)
    if not snapshot.exists or (snapshot.to_dict() or {}).get("owner_uid") != owner_uid:
        raise AppError("JOB_NOT_FOUND", "The job was not found.", 404)
    return snapshot.to_dict() or {}


async def list_jobs(owner_uid: str) -> list[dict[str, Any]]:
    def read() -> list[dict[str, Any]]:
        snapshots = get_firestore_client().collection(JOB_COLLECTION).where("owner_uid", "==", owner_uid).stream()
        items = [_job_view(item.to_dict() or {}) for item in snapshots]
        items.sort(key=lambda item: item.get("created_at", ""), reverse=True)
        return items[:100]

    return await asyncio.to_thread(read)


async def get_job(owner_uid: str, job_id: str) -> dict[str, Any]:
    document = await get_job_document(owner_uid, job_id)
    return _job_view(document)


async def cancel_job(owner_uid: str, job_id: str) -> dict[str, Any]:
    client = get_firestore_client()
    snapshot = await asyncio.to_thread(client.collection(JOB_COLLECTION).document(job_id).get)
    if not snapshot.exists or (snapshot.to_dict() or {}).get("owner_uid") != owner_uid:
        raise AppError("JOB_NOT_FOUND", "The job was not found.", 404)
    document = snapshot.to_dict() or {}
    if document.get("status") in TERMINAL_STATES:
        return _job_view(document)
    latest = await asyncio.to_thread(_conditional_update, snapshot.reference, {"status": "cancelled", "step": "cancelled", "progress": 100, "completed_at": _now(), "updated_at": _now(), **_clear_lease_fields()}, allowed_terminal=False)
    if latest.get("status") == "cancelled" and document.get("status") not in TERMINAL_STATES:
        from app.core.webhooks import schedule_job_webhooks
        schedule_job_webhooks(owner_uid, job_id, "cancelled")
    return _job_view(latest)


async def execute_job(job_id: str) -> dict[str, Any]:
    """Claim and prepare the media for transcription."""
    client = get_firestore_client()
    reference = client.collection(JOB_COLLECTION).document(job_id)
    snapshot = await asyncio.to_thread(reference.get)
    if not snapshot.exists:
        raise AppError("JOB_NOT_FOUND", "The job was not found.", 404)
    document = snapshot.to_dict() or {}
    if document.get("status") == "cancelled":
        return _job_view(document)
    if document.get("status") in TERMINAL_STATES:
        return _job_view(document)
    claimed = await asyncio.to_thread(_claim_job, reference)
    if claimed.get("_missing"):
        raise AppError("JOB_NOT_FOUND", "The job was not found.", 404)
    if claimed.get("_already_running"):
        logger.info("Skipping overlapping job attempt job_id=%s status=%s", job_id, claimed.get("status"))
        raise AppError("JOB_ALREADY_RUNNING", "The job is already being processed.", 503, retryable=True)
    if claimed.get("status") not in {"processing", "transcribing"}:
        return _job_view(claimed)
    lease_id = claimed.get("_lease_id")
    logger.info(
        "Claimed job job_id=%s status=%s resume=%s",
        job_id,
        claimed.get("status"),
        bool(claimed.get("normalized_object_name") and claimed.get("duration_seconds")),
    )
    try:
        result = await process_job_media(job_id, lease_id=lease_id)
    except AppError as exc:
        if exc.code in {"JOB_ALREADY_RUNNING", "JOB_LEASE_LOST"}:
            raise
        if exc.code == "JOB_CANCELLED":
            latest = await asyncio.to_thread(reference.get)
            return _job_view(latest.to_dict() or claimed)
        if exc.retryable:
            latest = await asyncio.to_thread(
                _conditional_update,
                reference,
                {
                    "status": "dispatched",
                    "step": "retry_wait",
                    "retry_count": int(document.get("retry_count", 0)) + 1,
                    "error_code": exc.code,
                    "error_message": exc.message,
                    "updated_at": _now(),
                    **_clear_lease_fields(),
                },
            )
            if latest.get("status") == "cancelled":
                return _job_view(latest)
            raise
        latest = await asyncio.to_thread(
            _conditional_update,
            reference,
            {
                "status": "failed",
                "step": "failed",
                "progress": 100,
                "error_code": exc.code,
                "error_message": exc.message,
                "completed_at": _now(),
                "updated_at": _now(),
                **_clear_lease_fields(),
            },
        )
        logger.info("Job failed without retry job_id=%s error_code=%s", job_id, exc.code)
        if latest.get("status") == "failed":
            from app.core.webhooks import schedule_job_webhooks
            schedule_job_webhooks(latest.get("owner_uid") or document.get("owner_uid"), job_id, "failed")
        return _job_view(latest)
    except Exception:
        logger.exception("Unhandled job processing failure job_id=%s", job_id)
        latest = await asyncio.to_thread(
            _conditional_update,
            reference,
            {
                "status": "failed",
                "step": "failed",
                "progress": 100,
                "error_code": "INTERNAL_ERROR",
                "error_message": "An unexpected error occurred while processing this job.",
                "completed_at": _now(),
                "updated_at": _now(),
                **_clear_lease_fields(),
            },
        )
        if latest.get("status") == "failed":
            from app.core.webhooks import schedule_job_webhooks
            schedule_job_webhooks(latest.get("owner_uid") or document.get("owner_uid"), job_id, "failed")
        return _job_view(latest)
    document.update(result)
    if result.get("status") in TERMINAL_STATES:
        from app.core.webhooks import schedule_job_webhooks
        schedule_job_webhooks(document.get("owner_uid"), job_id, result.get("status"))
    return _job_view(document)

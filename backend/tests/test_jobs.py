import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core import jobs
from app.core.errors import AppError


def test_create_job_resolves_firestore_and_enqueues():
    client = MagicMock()
    collections = {name: MagicMock() for name in ("media_assets", "jobs", "user_settings")}
    client.collection.side_effect = collections.__getitem__
    media_snapshot = collections["media_assets"].document.return_value.get.return_value
    media_snapshot.exists = True
    media_snapshot.to_dict.return_value = {"owner_uid": "test-user", "status": "ready"}
    collections["user_settings"].document.return_value.get.return_value.to_dict.return_value = {}
    job_ref = collections["jobs"].document.return_value
    batch = client.batch.return_value

    with (
        patch.object(jobs, "get_firestore_client", return_value=client) as get_client,
        patch.object(jobs, "enqueue_job", new_callable=AsyncMock) as enqueue_job,
        patch.object(jobs, "_conditional_update", side_effect=lambda reference, updates: updates),
    ):
        result = asyncio.run(jobs.create_job("test-user", "test-media", "transcription", None, None, None))

    get_client.assert_called()
    collections["media_assets"].document.assert_called_once_with("test-media")
    enqueue_job.assert_awaited_once_with(result["job_id"])
    batch.set.assert_called_once()
    saved_ref, saved_job = batch.set.call_args.args
    assert saved_ref is job_ref
    assert saved_job["job_id"] == result["job_id"]
    assert saved_job["media_id"] == "test-media"
    batch.commit.assert_called_once_with()
    assert result["status"] == "dispatched"


def test_execute_job_resolves_firestore_before_processing():
    client = MagicMock()
    job_id = "test-job-123"
    collection = client.collection.return_value
    job_ref = collection.document.return_value
    snapshot = job_ref.get.return_value
    snapshot.exists = True
    snapshot.to_dict.return_value = {"job_id": job_id, "status": "dispatched"}

    with (
        patch.object(jobs, "get_firestore_client", return_value=client) as get_client,
        patch.object(jobs, "_claim_job", return_value={"job_id": job_id, "status": "processing", "_lease_id": "lease-1"}) as claim_job,
        patch.object(jobs, "process_job_media", new_callable=AsyncMock) as process_media,
    ):
        process_media.return_value = {"status": "completed"}
        result = asyncio.run(jobs.execute_job(job_id))

    get_client.assert_called()
    client.collection.assert_called_with("jobs")
    collection.document.assert_called_with(job_id)
    job_ref.get.assert_called()
    claim_job.assert_called_once_with(job_ref)
    process_media.assert_awaited_once_with(job_id, lease_id="lease-1")
    assert result == {"job_id": job_id, "status": "completed"}


def test_execute_job_marks_unexpected_processing_error_failed():
    client = MagicMock()
    job_id = "test-job-unexpected-error"
    job_ref = client.collection.return_value.document.return_value
    snapshot = job_ref.get.return_value
    snapshot.exists = True
    snapshot.to_dict.return_value = {"job_id": job_id, "status": "dispatched"}

    with (
        patch.object(jobs, "get_firestore_client", return_value=client),
        patch.object(jobs, "_claim_job", return_value={"job_id": job_id, "status": "processing", "_lease_id": "lease-1"}),
        patch.object(jobs, "process_job_media", new_callable=AsyncMock, side_effect=RuntimeError("sensitive detail")),
        patch.object(jobs, "_conditional_update", side_effect=lambda reference, updates: updates),
    ):
        result = asyncio.run(jobs.execute_job(job_id))

    assert result["status"] == "failed"
    assert result["error_code"] == "INTERNAL_ERROR"
    assert "sensitive detail" not in result["error_message"]


def test_execute_job_marks_non_retryable_error_failed():
    client = MagicMock()
    job_id = "test-job-non-retryable"
    job_ref = client.collection.return_value.document.return_value
    snapshot = job_ref.get.return_value
    snapshot.exists = True
    snapshot.to_dict.return_value = {"job_id": job_id, "status": "dispatched"}
    error = AppError("MEDIA_PROCESSING_FAILED", "The media file could not be processed.", 422)

    with (
        patch.object(jobs, "get_firestore_client", return_value=client),
        patch.object(jobs, "_claim_job", return_value={"job_id": job_id, "status": "processing", "_lease_id": "lease-1"}),
        patch.object(jobs, "process_job_media", new_callable=AsyncMock, side_effect=error),
        patch.object(jobs, "_conditional_update", side_effect=lambda reference, updates: {**updates, "job_id": job_id}),
    ):
        result = asyncio.run(jobs.execute_job(job_id))

    assert result["status"] == "failed"
    assert result["error_code"] == "MEDIA_PROCESSING_FAILED"
    assert result["error_message"] == "The media file could not be processed."
    assert result["step"] == "failed"


def test_execute_job_rejects_overlapping_attempt_with_live_lease():
    client = MagicMock()
    job_id = "test-job-overlap"
    job_ref = client.collection.return_value.document.return_value
    snapshot = job_ref.get.return_value
    snapshot.exists = True
    snapshot.to_dict.return_value = {"job_id": job_id, "status": "transcribing"}

    with (
        patch.object(jobs, "get_firestore_client", return_value=client),
        patch.object(
            jobs,
            "_claim_job",
            return_value={"job_id": job_id, "status": "transcribing", "_already_running": True},
        ),
        patch.object(jobs, "process_job_media", new_callable=AsyncMock) as process_media,
        pytest.raises(AppError) as error,
    ):
        asyncio.run(jobs.execute_job(job_id))

    assert error.value.code == "JOB_ALREADY_RUNNING"
    assert error.value.retryable is True
    assert error.value.status_code == 503
    process_media.assert_not_called()


def test_execute_job_reclaims_after_lease_expires():
    client = MagicMock()
    job_id = "test-job-reclaim"
    job_ref = client.collection.return_value.document.return_value
    snapshot = job_ref.get.return_value
    snapshot.exists = True
    snapshot.to_dict.return_value = {
        "job_id": job_id,
        "status": "transcribing",
        "normalized_object_name": "users/u/jobs/j/normalized/audio.mp3",
        "duration_seconds": 4510.851,
        "started_at": datetime(2026, 12, 28, 13, 29, 49, tzinfo=timezone.utc),
    }

    with (
        patch.object(jobs, "get_firestore_client", return_value=client),
        patch.object(
            jobs,
            "_claim_job",
            return_value={
                "job_id": job_id,
                "status": "transcribing",
                "normalized_object_name": "users/u/jobs/j/normalized/audio.mp3",
                "duration_seconds": 4510.851,
                "_lease_id": "lease-2",
            },
        ),
        patch.object(jobs, "process_job_media", new_callable=AsyncMock) as process_media,
    ):
        process_media.return_value = {"job_id": job_id, "status": "completed"}
        result = asyncio.run(jobs.execute_job(job_id))

    process_media.assert_awaited_once_with(job_id, lease_id="lease-2")
    assert result["status"] == "completed"


def test_execute_job_does_not_restart_cancelled_job():
    client = MagicMock()
    job_id = "test-job-cancelled"
    job_ref = client.collection.return_value.document.return_value
    snapshot = job_ref.get.return_value
    snapshot.exists = True
    snapshot.to_dict.return_value = {"job_id": job_id, "status": "cancelled", "step": "cancelled"}

    with (
        patch.object(jobs, "get_firestore_client", return_value=client),
        patch.object(jobs, "_claim_job") as claim_job,
        patch.object(jobs, "process_job_media", new_callable=AsyncMock) as process_media,
    ):
        result = asyncio.run(jobs.execute_job(job_id))

    claim_job.assert_not_called()
    process_media.assert_not_called()
    assert result["status"] == "cancelled"


def test_live_lease_is_active_and_expired_lease_is_not():
    now = datetime(2026, 12, 28, 13, 40, tzinfo=timezone.utc)
    live = {"status": "transcribing", "lease_expires_at": now + timedelta(seconds=30)}
    expired = {"status": "transcribing", "lease_expires_at": now - timedelta(seconds=1)}
    missing = {"status": "transcribing"}
    assert jobs._lease_is_active(live, now) is True
    assert jobs._lease_is_active(expired, now) is False
    assert jobs._lease_is_active(missing, now) is False


def test_enqueue_job_sets_dispatch_deadline_above_cloud_run_timeout():
    settings = MagicMock(
        firebase_project_id="project",
        tasks_location="asia-east1",
        tasks_queue="amvo-jobs",
        worker_service_url="https://worker.example",
        worker_service_account_email="worker@example.iam.gserviceaccount.com",
        api_prefix="/api/v1",
    )
    client = MagicMock()
    client.queue_path.return_value = "projects/project/locations/asia-east1/queues/amvo-jobs"

    with (
        patch.object(jobs, "get_settings", return_value=settings),
        patch.object(jobs.tasks_v2, "CloudTasksClient", return_value=client),
    ):
        asyncio.run(jobs.enqueue_job("job-123"))

    task = client.create_task.call_args.kwargs["request"]["task"]
    assert task["dispatch_deadline"].seconds == jobs.TASK_DISPATCH_DEADLINE_SECONDS
    assert jobs.TASK_DISPATCH_DEADLINE_SECONDS > 900

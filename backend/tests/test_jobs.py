import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from app.core import jobs


def test_create_job_resolves_firestore_and_enqueues():
    client = MagicMock()
    media_collection = MagicMock()
    job_collection = MagicMock()
    client.collection.side_effect = {"media_assets": media_collection, "jobs": job_collection}.__getitem__
    media_snapshot = media_collection.document.return_value.get.return_value
    media_snapshot.exists = True
    media_snapshot.to_dict.return_value = {"owner_uid": "test-user", "status": "ready"}
    job_ref = job_collection.document.return_value
    batch = client.batch.return_value

    with (
        patch.object(jobs, "get_firestore_client", return_value=client) as get_client,
        patch.object(jobs, "enqueue_job", new_callable=AsyncMock) as enqueue_job,
    ):
        result = asyncio.run(jobs.create_job("test-user", "test-media", "transcription", None, None, None))

    get_client.assert_called_once_with()
    media_collection.document.assert_called_once_with("test-media")
    enqueue_job.assert_awaited_once_with(result["job_id"])
    batch.set.assert_called_once()
    saved_ref, saved_job = batch.set.call_args.args
    assert saved_ref is job_ref
    assert saved_job["job_id"] == result["job_id"]
    assert saved_job["media_id"] == "test-media"
    batch.commit.assert_called_once_with()
    job_ref.update.assert_called_once()
    assert job_ref.update.call_args.args[0]["status"] == "dispatched"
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
        patch.object(jobs, "process_job_media", new_callable=AsyncMock) as process_media,
    ):
        process_media.return_value = {"status": "completed"}
        result = asyncio.run(jobs.execute_job(job_id))

    get_client.assert_called_once_with()
    client.collection.assert_called_once_with("jobs")
    collection.document.assert_called_once_with(job_id)
    job_ref.get.assert_called_once_with()
    job_ref.update.assert_called_once()
    assert job_ref.update.call_args.args[0]["status"] == "processing"
    process_media.assert_awaited_once_with(job_id)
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
        patch.object(jobs, "process_job_media", new_callable=AsyncMock, side_effect=RuntimeError("sensitive detail")),
        patch.object(jobs, "_conditional_update", side_effect=lambda reference, updates: updates),
    ):
        result = asyncio.run(jobs.execute_job(job_id))

    assert result["status"] == "failed"
    assert result["error_code"] == "INTERNAL_ERROR"
    assert "sensitive detail" not in result["error_message"]

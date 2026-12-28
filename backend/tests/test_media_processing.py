import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from app.core import media_processing


def test_retry_reuses_normalized_audio_and_completed_segments():
    job = {
        "job_id": "job-resume",
        "owner_uid": "user-1",
        "media_id": "media-1",
        "status": "transcribing",
        "progress": 50,
        "language": "zh-HK",
        "job_type": "transcription",
        "normalized_object_name": "users/user-1/jobs/job-resume/normalized/audio.mp3",
        "duration_seconds": 600,
        "normalized_size_bytes": 1234,
        "source_format": "mov,mp4,m4a,3gp,3g2,mj2",
        "transcription_prompt": "prompt",
        "summary_prompt": "summary",
    }
    media = {"owner_uid": "user-1", "filename": "meeting.m4a"}
    job_snapshot = MagicMock()
    job_snapshot.reference.get.return_value.to_dict.return_value = {"status": "transcribing"}
    media_snapshot = MagicMock()
    media_snapshot.exists = True
    media_snapshot.to_dict.return_value = media
    job_snapshot.exists = True
    job_snapshot.to_dict.return_value = job

    collections = {"jobs": MagicMock(), "media_assets": MagicMock()}
    collections["jobs"].document.return_value.get.return_value = job_snapshot
    collections["media_assets"].document.return_value.get.return_value = media_snapshot
    client = MagicMock()
    client.collection.side_effect = collections.__getitem__

    normalized_blob = MagicMock()
    normalized_blob.exists.return_value = True
    segment_blob = MagicMock()
    segment_blob.exists.side_effect = [True, False]
    segment_blob.download_as_bytes.return_value = b'{"index": 1, "text": "first segment", "warnings": []}'
    missing_blob = MagicMock()
    missing_blob.exists.return_value = False
    transcript_blob = MagicMock()

    def blob_for(name: str):
        if name.endswith("normalized/audio.mp3"):
            return normalized_blob
        if name.endswith("segments/segment-0000.json"):
            return segment_blob
        if "/segments/" in name:
            return missing_blob
        return transcript_blob

    bucket = MagicMock()
    bucket.blob.side_effect = blob_for
    storage_client = MagicMock()
    storage_client.bucket.return_value = bucket

    async def fake_transcribe(*args, **kwargs):
        assert kwargs["completed_chunks"] == {0: "first segment"}
        assert kwargs["job_id"] == "job-resume"
        return "first segment\n\nsecond segment", 2

    with (
        patch.object(media_processing, "get_firestore_client", return_value=client),
        patch.object(media_processing, "get_settings", return_value=MagicMock(storage_bucket="bucket", firebase_project_id="project")),
        patch.object(media_processing.storage, "Client", return_value=storage_client),
        patch.object(media_processing, "prepare_media", new_callable=AsyncMock) as prepare_media,
        patch.object(media_processing, "transcribe_file", side_effect=fake_transcribe),
        patch.object(media_processing, "_conditional_update", side_effect=lambda reference, updates: {**job, **updates}),
    ):
        result = asyncio.run(media_processing.process_job_media("job-resume", lease_id="lease-1"))

    prepare_media.assert_not_called()
    normalized_blob.download_to_filename.assert_called()
    assert result["status"] == "completed"
    assert result["transcript_segment_count"] == 2

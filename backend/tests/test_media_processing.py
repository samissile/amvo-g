import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from app.core import media_processing


def test_prepare_media_normalizes_audio_to_16khz_64kbps_mono_with_loudnorm():
    job = {"job_id": "job-norm", "owner_uid": "user-1"}
    media = {"object_name": "users/user-1/media/source.m4a"}
    commands: list[list[str]] = []

    def fake_download(bucket, object_name, destination):
        destination.write_bytes(b"source-bytes")

    def fake_run(command):
        commands.append(command)
        if command[0] == "ffprobe":
            return MagicMock(stdout='{"format": {"duration": "12.5", "format_name": "mov,mp4,m4a,3gp,3g2,mj2"}}')
        Path(command[-1]).write_bytes(b"normalized-mp3")
        return MagicMock(stdout="")

    bucket = MagicMock()
    blob = MagicMock()
    bucket.blob.return_value = blob
    storage_client = MagicMock()
    storage_client.bucket.return_value = bucket

    with (
        patch.object(media_processing, "get_settings", return_value=MagicMock(storage_bucket="bucket", firebase_project_id="project")),
        patch.object(media_processing.storage, "Client", return_value=storage_client),
        patch.object(media_processing, "_download", side_effect=fake_download),
        patch.object(media_processing, "_run", side_effect=fake_run),
    ):
        result = media_processing._prepare(job, media)

    ffmpeg = next(command for command in commands if command[0] == "ffmpeg")
    assert "-vn" in ffmpeg
    assert ffmpeg[ffmpeg.index("-af") + 1] == media_processing.AUDIO_LOUDNORM_FILTER
    assert ffmpeg[ffmpeg.index("-af") + 1].startswith("loudnorm=")
    assert "I=-16" in ffmpeg[ffmpeg.index("-af") + 1]
    assert "TP=-1.5" in ffmpeg[ffmpeg.index("-af") + 1]
    assert ffmpeg[ffmpeg.index("-ac") + 1] == "1"
    assert ffmpeg[ffmpeg.index("-ar") + 1] == "16000"
    assert ffmpeg[ffmpeg.index("-c:a") + 1] == "libmp3lame"
    assert ffmpeg[ffmpeg.index("-b:a") + 1] == "64k"
    assert "96k" not in ffmpeg
    assert result["duration_seconds"] == 12.5
    assert result["normalized_object_name"] == "users/user-1/jobs/job-norm/normalized/audio.mp3"
    blob.upload_from_filename.assert_called_once()
    assert blob.upload_from_filename.call_args.kwargs["content_type"] == "audio/mpeg"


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


def test_timed_out_segments_mark_job_partially_completed_and_skip_empty_analysis():
    job = {
        "job_id": "job-timeout",
        "owner_uid": "user-1",
        "media_id": "media-1",
        "status": "transcribing",
        "progress": 25,
        "language": "zh-HK",
        "job_type": "transcription_analysis",
        "normalized_object_name": "users/user-1/jobs/job-timeout/normalized/audio.mp3",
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
    missing_blob = MagicMock()
    missing_blob.exists.return_value = False
    transcript_blob = MagicMock()

    def blob_for(name: str):
        if name.endswith("normalized/audio.mp3"):
            return normalized_blob
        if "/segments/" in name:
            return missing_blob
        return transcript_blob

    bucket = MagicMock()
    bucket.blob.side_effect = blob_for
    storage_client = MagicMock()
    storage_client.bucket.return_value = bucket
    updates: list[dict] = []

    async def fake_transcribe(*args, **kwargs):
        kwargs["quality_callback"](1, [{
            "code": "segment_timeout",
            "severity": "warning",
            "message": "This segment exceeded the 30-second transcription time limit and was skipped.",
        }])
        kwargs["quality_callback"](2, [{
            "code": "segment_timeout",
            "severity": "warning",
            "message": "This segment exceeded the 30-second transcription time limit and was skipped.",
        }])
        return (
            "[Segment 1 skipped: transcription exceeded the 30-second time limit.]\n\n"
            "[Segment 2 skipped: transcription exceeded the 30-second time limit.]",
            2,
        )

    def capture_update(reference, payload):
        updates.append(payload)
        return {**job, **payload}

    with (
        patch.object(media_processing, "get_firestore_client", return_value=client),
        patch.object(media_processing, "get_settings", return_value=MagicMock(storage_bucket="bucket", firebase_project_id="project")),
        patch.object(media_processing.storage, "Client", return_value=storage_client),
        patch.object(media_processing, "prepare_media", new_callable=AsyncMock),
        patch.object(media_processing, "transcribe_file", side_effect=fake_transcribe),
        patch.object(media_processing, "analyze_transcript", new_callable=AsyncMock) as analyze_transcript,
        patch.object(media_processing, "_conditional_update", side_effect=capture_update),
    ):
        result = asyncio.run(media_processing.process_job_media("job-timeout", lease_id="lease-1"))

    analyze_transcript.assert_not_called()
    assert result["status"] == "partially_completed"
    assert any(update.get("status") == "partially_completed" for update in updates)
    assert result["transcript_quality_warnings"][0]["code"] == "segment_timeout"

"""Secure media preparation for a claimed job."""

import asyncio
import json
import logging
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from google.cloud import storage, firestore

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.firestore import get_firestore_client
from app.core.transcription import transcribe_file
from app.core.analysis import analyze_transcript


JOB_COLLECTION = "jobs"
MEDIA_COLLECTION = "media_assets"
PROCESS_TIMEOUT_SECONDS = 900
# Single-pass EBU R128 loudness normalization for long speech with occasional loud spikes.
AUDIO_LOUDNORM_FILTER = "loudnorm=I=-16:TP=-1.5:LRA=11"
logger = logging.getLogger(__name__)


def _conditional_update(reference, updates: dict[str, Any]) -> dict[str, Any]:
    transaction = get_firestore_client().transaction()

    @firestore.transactional
    def apply(transaction):
        snapshot = reference.get(transaction=transaction)
        current = snapshot.to_dict() or {}
        if not snapshot.exists or current.get("status") in {"cancelled", "completed", "partially_completed", "failed"}:
            return current
        transaction.update(reference, updates)
        return {**current, **updates}

    return apply(transaction)


def _run(command: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            timeout=PROCESS_TIMEOUT_SECONDS,
        )
    except FileNotFoundError as exc:
        raise AppError("MEDIA_TOOL_NOT_INSTALLED", "The media processing tool is unavailable.", 503) from exc
    except subprocess.TimeoutExpired as exc:
        raise AppError("MEDIA_PROCESSING_TIMEOUT", "Media processing exceeded the time limit.", 408, retryable=True) from exc
    except subprocess.CalledProcessError as exc:
        raise AppError("MEDIA_PROCESSING_FAILED", "The media file could not be processed.", 422, details={"tool": command[0]}) from exc


def _download(bucket: storage.Bucket, object_name: str, destination: Path) -> None:
    bucket.blob(object_name).download_to_filename(str(destination))


def _segment_object_name(owner_uid: str, job_id: str, index: int) -> str:
    return f"users/{owner_uid}/jobs/{job_id}/segments/segment-{index:04d}.json"


def _load_completed_segments(bucket: storage.Bucket, job: dict[str, Any]) -> tuple[dict[int, str], list[dict[str, Any]]]:
    completed: dict[int, str] = {}
    warnings: list[dict[str, Any]] = []
    owner_uid = job["owner_uid"]
    job_id = job["job_id"]
    index = 0
    while True:
        blob = bucket.blob(_segment_object_name(owner_uid, job_id, index))
        if not blob.exists():
            break
        payload = json.loads(blob.download_as_bytes().decode("utf-8"))
        text = payload.get("text")
        if not isinstance(text, str):
            break
        completed[index] = text
        for warning in payload.get("warnings") or []:
            if isinstance(warning, dict):
                warnings.append({**warning, "segment": index + 1})
        index += 1
    return completed, warnings


def _prepare(job: dict[str, Any], media: dict[str, Any]) -> dict[str, Any]:
    bucket_name = get_settings().storage_bucket
    if not bucket_name:
        raise AppError("STORAGE_NOT_CONFIGURED", "Cloud Storage is not configured.", 503)
    client = storage.Client(project=get_settings().firebase_project_id)
    bucket = client.bucket(bucket_name)

    with tempfile.TemporaryDirectory(prefix=f"amvo-{job['job_id']}-") as temp_dir:
        work = Path(temp_dir)
        source = work / "source-media"
        normalized = work / "normalized.mp3"
        _download(bucket, media["object_name"], source)
        probe = _run(["ffprobe", "-v", "error", "-show_entries", "format=duration,format_name", "-of", "json", str(source)])
        probe_data = json.loads(probe.stdout or "{}")
        format_data = probe_data.get("format", {})
        duration = float(format_data.get("duration") or 0)
        if duration <= 0:
            raise AppError("MEDIA_DURATION_INVALID", "The media duration could not be determined.", 422)
        if duration > 24 * 60 * 60:
            raise AppError("MEDIA_TOO_LONG", "Media longer than 24 hours is not supported.", 413)

        _run([
            "ffmpeg", "-y", "-i", str(source), "-vn",
            "-af", AUDIO_LOUDNORM_FILTER,
            "-ac", "1", "-ar", "16000",
            "-c:a", "libmp3lame", "-b:a", "64k", str(normalized),
        ])
        normalized_object = f"users/{job['owner_uid']}/jobs/{job['job_id']}/normalized/audio.mp3"
        normalized_blob = bucket.blob(normalized_object)
        normalized_blob.upload_from_filename(str(normalized), content_type="audio/mpeg")
        return {
            "normalized_object_name": normalized_object,
            "duration_seconds": round(duration, 3),
            "normalized_size_bytes": normalized.stat().st_size,
            "source_format": format_data.get("format_name"),
        }


async def prepare_media(job: dict[str, Any], media: dict[str, Any]) -> dict[str, Any]:
    return await asyncio.to_thread(_prepare, job, media)


def _job_stop_reason(job_id: str, lease_id: str | None) -> str | None:
    snapshot = get_firestore_client().collection(JOB_COLLECTION).document(job_id).get()
    current = snapshot.to_dict() or {}
    if not snapshot.exists or current.get("status") == "cancelled":
        return "cancelled"
    if current.get("status") in {"completed", "partially_completed", "failed"}:
        return "terminal"
    if lease_id and current.get("lease_id") and current.get("lease_id") != lease_id:
        return "lease_lost"
    return None


async def _heartbeat_loop(job_id: str, lease_id: str, stop: asyncio.Event) -> None:
    from app.core.jobs import HEARTBEAT_INTERVAL_SECONDS, refresh_job_lease

    while True:
        try:
            await asyncio.wait_for(stop.wait(), timeout=HEARTBEAT_INTERVAL_SECONDS)
            return
        except TimeoutError:
            owned = await asyncio.to_thread(refresh_job_lease, job_id, lease_id)
            if not owned:
                return


async def process_job_media(job_id: str, lease_id: str | None = None) -> dict[str, Any]:
    client = get_firestore_client()
    job_snapshot = await asyncio.to_thread(client.collection(JOB_COLLECTION).document(job_id).get)
    if not job_snapshot.exists:
        raise AppError("JOB_NOT_FOUND", "The job was not found.", 404)
    job = job_snapshot.to_dict() or {}
    if job.get("status") in {"cancelled", "completed", "partially_completed", "failed"}:
        return {"job_id": job_id, "status": job.get("status")}
    from app.api.settings import DEFAULT_TRANSCRIPTION, DEFAULT_SUMMARY
    job.setdefault("transcription_prompt", DEFAULT_TRANSCRIPTION)
    job.setdefault("summary_prompt", DEFAULT_SUMMARY)
    media_snapshot = await asyncio.to_thread(client.collection(MEDIA_COLLECTION).document(job["media_id"]).get)
    if not media_snapshot.exists:
        raise AppError("MEDIA_NOT_FOUND", "The job media was not found.", 404)
    media = media_snapshot.to_dict() or {}
    if media.get("owner_uid") != job.get("owner_uid"):
        raise AppError("MEDIA_NOT_FOUND", "The job media was not found.", 404)

    stop_heartbeat = asyncio.Event()
    heartbeat_task = asyncio.create_task(_heartbeat_loop(job_id, lease_id, stop_heartbeat)) if lease_id else None
    try:
        return await _process_claimed_job(job_id, job, media, job_snapshot, lease_id)
    finally:
        stop_heartbeat.set()
        if heartbeat_task:
            await asyncio.gather(heartbeat_task, return_exceptions=True)


async def _process_claimed_job(
    job_id: str,
    job: dict[str, Any],
    media: dict[str, Any],
    job_snapshot,
    lease_id: str | None,
) -> dict[str, Any]:
    bucket_name = get_settings().storage_bucket
    if not bucket_name:
        raise AppError("STORAGE_NOT_CONFIGURED", "Cloud Storage is not configured.", 503)
    bucket = storage.Client(project=get_settings().firebase_project_id).bucket(bucket_name)

    reused_normalized = False
    result: dict[str, Any] | None = None
    normalized_object_name = job.get("normalized_object_name")
    duration_seconds = job.get("duration_seconds")
    if normalized_object_name and duration_seconds:
        exists = await asyncio.to_thread(bucket.blob(normalized_object_name).exists)
        if exists:
            result = {
                "normalized_object_name": normalized_object_name,
                "duration_seconds": duration_seconds,
                "normalized_size_bytes": job.get("normalized_size_bytes"),
                "source_format": job.get("source_format"),
            }
            reused_normalized = True
            logger.info("Reusing normalized audio for job_id=%s", job_id)

    if result is None:
        result = await prepare_media(job, media)

    now = datetime.now(timezone.utc)
    updated = await asyncio.to_thread(_conditional_update, job_snapshot.reference, {
        "status": "transcribing", "step": "transcribing",
        "progress": job.get("progress") if reused_normalized and job.get("progress") else 25,
        "normalized_object_name": result["normalized_object_name"],
        "duration_seconds": result["duration_seconds"],
        "normalized_size_bytes": result["normalized_size_bytes"],
        "source_format": result["source_format"], "updated_at": now,
    })
    if updated.get("status") != "transcribing":
        return {"job_id": job_id, "status": updated.get("status")}

    completed_chunks, restored_warnings = await asyncio.to_thread(_load_completed_segments, bucket, job)
    if completed_chunks:
        logger.info(
            "Resuming transcription job_id=%s completed_segments=%s",
            job_id,
            len(completed_chunks),
        )
    segment_quality_warnings: list[dict[str, Any]] = list(restored_warnings)

    def check_segment(current: int, warnings: list[dict[str, str]]) -> None:
        for warning in warnings:
            segment_quality_warnings.append({**warning, "segment": current})

    def update_progress(current: int, total: int) -> None:
        _conditional_update(job_snapshot.reference, {
            "status": "transcribing", "step": "transcribing",
            "progress": 25 + int((current / total) * 50),
            "current_segment": current, "total_segments": total,
            "updated_at": datetime.now(timezone.utc),
        })

    def persist_segment(current: int, text: str, warnings: list[dict[str, str]]) -> None:
        payload = json.dumps({"index": current, "text": text, "warnings": warnings}, ensure_ascii=False)
        bucket.blob(_segment_object_name(job["owner_uid"], job_id, current - 1)).upload_from_string(
            payload, content_type="application/json"
        )
        _conditional_update(job_snapshot.reference, {
            "status": "transcribing", "step": "transcribing",
            "completed_segments": current,
            "current_segment": current,
            "updated_at": datetime.now(timezone.utc),
        })

    def should_stop() -> bool:
        reason = _job_stop_reason(job_id, lease_id)
        if reason == "cancelled":
            raise AppError("JOB_CANCELLED", "The job was cancelled.", 409)
        if reason == "lease_lost":
            raise AppError("JOB_LEASE_LOST", "Another attempt is processing this job.", 503, retryable=True)
        return reason == "terminal"

    with tempfile.TemporaryDirectory(prefix=f"amvo-transcribe-{job_id}-") as temp_dir:
        normalized_path = Path(temp_dir) / "normalized.mp3"
        await asyncio.to_thread(bucket.blob(result["normalized_object_name"]).download_to_filename, str(normalized_path))
        transcript, segment_count = await transcribe_file(
            normalized_path,
            result["duration_seconds"],
            job.get("language"),
            progress_callback=update_progress,
            custom_prompt=job.get("transcription_prompt"),
            quality_callback=check_segment,
            job_id=job_id,
            completed_chunks=completed_chunks,
            segment_complete_callback=persist_segment,
            should_stop=should_stop,
        )
        latest_snapshot = await asyncio.to_thread(job_snapshot.reference.get)
        latest_status = (latest_snapshot.to_dict() or {}).get("status")
        if latest_status != "transcribing":
            return {"job_id": job_id, "status": latest_status}
        quality_warnings = segment_quality_warnings
        text_path = Path(temp_dir) / "transcript.txt"
        json_path = Path(temp_dir) / "transcript.json"
        text_path.write_text(transcript, encoding="utf-8")
        json_path.write_text(
            json.dumps({"text": transcript, "language": job.get("language"), "segments": segment_count, "quality_warnings": quality_warnings}, ensure_ascii=False),
            encoding="utf-8",
        )
        base = f"users/{job['owner_uid']}/jobs/{job_id}/transcript"
        text_object = f"{base}/transcript.txt"
        json_object = f"{base}/transcript.json"
        await asyncio.to_thread(bucket.blob(text_object).upload_from_filename, str(text_path), content_type="text/plain; charset=utf-8")
        await asyncio.to_thread(bucket.blob(json_object).upload_from_filename, str(json_path), content_type="application/json")
        analysis_object = None
        analysis_markdown_object = None
        analysis_result = None
        skipped_segments = {
            warning.get("segment")
            for warning in quality_warnings
            if warning.get("code") == "segment_timeout"
        }
        all_segments_skipped = bool(segment_count) and len(skipped_segments) >= segment_count
        if job.get("job_type") == "transcription_analysis" and transcript.strip() and not all_segments_skipped:
            analysis_state = await asyncio.to_thread(_conditional_update, job_snapshot.reference, {"status": "analyzing", "step": "analyzing", "progress": 80, "updated_at": datetime.now(timezone.utc)})
            if analysis_state.get("status") != "analyzing":
                return {"job_id": job_id, "status": analysis_state.get("status")}
            analysis_result = await analyze_transcript(transcript, job.get("analysis_profile"), job.get("summary_prompt"), media.get("filename"))
            analysis_path = Path(temp_dir) / "analysis.json"
            markdown_path = Path(temp_dir) / "analysis.md"
            analysis_path.write_text(json.dumps(analysis_result, ensure_ascii=False, indent=2), encoding="utf-8")
            markdown_path.write_text(
                "# Summary\n\n" + analysis_result["summary"] + "\n",
                encoding="utf-8",
            )
            analysis_base = f"users/{job['owner_uid']}/jobs/{job_id}/analysis"
            analysis_object = f"{analysis_base}/analysis.json"
            analysis_markdown_object = f"{analysis_base}/analysis.md"
            await asyncio.to_thread(bucket.blob(analysis_object).upload_from_filename, str(analysis_path), content_type="application/json")
            await asyncio.to_thread(bucket.blob(analysis_markdown_object).upload_from_filename, str(markdown_path), content_type="text/markdown; charset=utf-8")

    completed_at = datetime.now(timezone.utc)
    skipped_timeout = any(warning.get("code") == "segment_timeout" for warning in quality_warnings)
    status = "partially_completed" if skipped_timeout else "completed"
    completed = await asyncio.to_thread(_conditional_update, job_snapshot.reference, {
        "status": status, "step": status, "progress": 100,
        "transcript_text_object": text_object, "transcript_json_object": json_object,
        "transcript_segment_count": segment_count, "transcript_quality_warnings": quality_warnings, "analysis_object": analysis_object,
        "analysis_markdown_object": analysis_markdown_object,
        "analysis_summary": analysis_result["summary"][:1000] if analysis_result else None,
        "completed_at": completed_at, "updated_at": completed_at,
        "lease_id": None, "lease_expires_at": None, "heartbeat_at": None,
    })
    if completed.get("status") != status:
        return {"job_id": job_id, "status": completed.get("status")}
    return {
        "job_id": job_id,
        "status": status,
        "normalized_object_name": result["normalized_object_name"],
        "duration_seconds": result["duration_seconds"],
        "transcript_text_object": text_object,
        "transcript_json_object": json_object,
                "transcript_segment_count": segment_count, "transcript_quality_warnings": quality_warnings, "analysis_object": analysis_object,
        "analysis_markdown_object": analysis_markdown_object,
    }

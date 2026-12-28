"""Secure media preparation for a claimed job."""

import asyncio
import json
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
            "ffmpeg", "-y", "-i", str(source), "-vn", "-ac", "1", "-ar", "16000",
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


async def process_job_media(job_id: str) -> dict[str, Any]:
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

    result = await prepare_media(job, media)
    now = datetime.now(timezone.utc)
    updated = await asyncio.to_thread(_conditional_update, job_snapshot.reference, {
        "status": "transcribing", "step": "transcribing", "progress": 25,
        "normalized_object_name": result["normalized_object_name"],
        "duration_seconds": result["duration_seconds"],
        "normalized_size_bytes": result["normalized_size_bytes"],
        "source_format": result["source_format"], "updated_at": now,
    })
    if updated.get("status") != "transcribing":
        return {"job_id": job_id, "status": updated.get("status")}

    bucket = storage.Client(project=get_settings().firebase_project_id).bucket(get_settings().storage_bucket)
    segment_quality_warnings: list[dict[str, Any]] = []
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
        )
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
        if job.get("job_type") == "transcription_analysis":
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
    status = "completed"
    completed = await asyncio.to_thread(_conditional_update, job_snapshot.reference, {
        "status": status, "step": "completed", "progress": 100,
        "transcript_text_object": text_object, "transcript_json_object": json_object,
        "transcript_segment_count": segment_count, "transcript_quality_warnings": quality_warnings, "analysis_object": analysis_object,
        "analysis_markdown_object": analysis_markdown_object,
        "analysis_summary": analysis_result["summary"][:1000] if analysis_result else None,
        "completed_at": completed_at, "updated_at": completed_at,
    })
    if completed.get("status") != "completed":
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

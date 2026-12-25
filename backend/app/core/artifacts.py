"""Owner-checked artifact access helpers."""

import asyncio
from datetime import timedelta

from app.core.errors import AppError
from app.core.jobs import get_job_document
from app.core.storage import create_object_download_url


ARTIFACT_FIELDS = {
    "transcript": "transcript_text_object",
    "transcript-json": "transcript_json_object",
    "analysis": "analysis_object",
    "analysis-markdown": "analysis_markdown_object",
}


async def create_job_artifact_url(owner_uid: str, job_id: str, artifact: str) -> dict[str, str]:
    field = ARTIFACT_FIELDS.get(artifact)
    if not field:
        raise AppError("ARTIFACT_NOT_FOUND", "The requested artifact was not found.", 404)
    job = await get_job_document(owner_uid, job_id)
    object_name = job.get(field)
    if not object_name:
        raise AppError("ARTIFACT_NOT_READY", "The requested artifact is not available yet.", 409)
    url = await create_object_download_url(object_name)
    return {"job_id": job_id, "artifact": artifact, "download_url": url, "expires_in_seconds": "900"}

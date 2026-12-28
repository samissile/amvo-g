"""Gemini-first transcription with an OpenAI-compatible fallback provider."""

import asyncio
import base64
import json
import random
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from app.core.config import get_settings
from app.core.errors import AppError


MAX_SEGMENTS = 300
MAX_RESPONSE_BYTES = 20 * 1024 * 1024
MAX_QUALITY_REPROCESS_ATTEMPTS = 2


def check_transcript_quality(text: str, duration_seconds: float | None = None) -> list[dict[str, str]]:
    """Local deterministic checks; transcript text is never sent to an AI service."""
    import re

    normalized = re.sub(r"\s+", " ", text).strip()
    tokens = re.findall(r"[\w\u3400-\u9fff]+", normalized.casefold())
    warnings: list[dict[str, str]] = []
    repeated = None
    for width in range(2, min(9, len(tokens) // 3 + 1)):
        counts: dict[tuple[str, ...], int] = {}
        for start in range(len(tokens) - width + 1):
            phrase = tuple(tokens[start:start + width])
            counts[phrase] = counts.get(phrase, 0) + 1
        candidates = [(phrase, count) for phrase, count in counts.items() if count >= 5]
        if candidates:
            repeated = max(candidates, key=lambda item: item[1])
            break
    if repeated:
        phrase, count = repeated
        warnings.append({"code": "repeated_phrase", "severity": "warning", "message": f'A phrase repeats {count} times: “{" ".join(phrase)}”. Review this segment for transcription looping.'})
    if duration_seconds and duration_seconds > 60 and len(tokens) >= 8 and len(tokens) / (duration_seconds / 60) < 8:
        warnings.append({"code": "possibly_truncated", "severity": "warning", "message": "This segment is unusually short for its audio duration; it may be incomplete."})
    return warnings


def _transcribe_gemini(audio_path: Path, language: str | None, custom_prompt: str | None = None) -> str:
    settings = get_settings()
    if not settings.gemini_api_key:
        raise AppError("GEMINI_NOT_CONFIGURED", "The official Gemini transcription API is not configured.", 503)
    instruction = custom_prompt.strip() if custom_prompt and custom_prompt.strip() else "Transcribe the provided audio verbatim. Return only the transcript text."
    if language:
        instruction += f" The expected language is {language}."
    payload = {"contents": [{"parts": [
        {"text": instruction},
        {"inline_data": {"mime_type": "audio/mpeg", "data": base64.b64encode(audio_path.read_bytes()).decode("ascii")}},
    ]}], "generationConfig": {"temperature": 0}}
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{settings.gemini_transcription_model}:generateContent?key={settings.gemini_api_key}"
    request = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=300) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise AppError("TRANSCRIPTION_RESPONSE_TOO_LARGE", "The transcription response exceeded the allowed size.", 502)
            data: dict[str, Any] = json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise AppError("TRANSCRIPTION_PROVIDER_ERROR", "The Gemini transcription provider rejected the request.", 502, retryable=exc.code >= 500 or exc.code == 429, details={"provider_status": exc.code}) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise AppError("TRANSCRIPTION_PROVIDER_UNAVAILABLE", "The Gemini transcription provider could not be reached.", 503, retryable=True) from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AppError("TRANSCRIPTION_RESPONSE_INVALID", "The Gemini transcription provider returned an invalid response.", 502) from exc
    try:
        text = "".join(part["text"] for part in data["candidates"][0]["content"]["parts"] if "text" in part)
    except (KeyError, IndexError, TypeError) as exc:
        raise AppError("TRANSCRIPTION_RESPONSE_INVALID", "The Gemini response did not contain transcript text.", 502) from exc
    if not text.strip():
        raise AppError("TRANSCRIPTION_EMPTY", "The Gemini provider returned an empty transcript.", 502, retryable=True)
    return text.strip()


def _transcribe_segment_fallback(audio_path: Path, language: str | None, custom_prompt: str | None = None) -> str:
    settings = get_settings()
    if not settings.transcription_api_endpoint or not settings.transcription_api_key:
        raise AppError(
            "TRANSCRIPTION_NOT_CONFIGURED",
            "A transcription endpoint and API key must be configured before jobs can transcribe audio.",
            503,
        )

    audio = base64.b64encode(audio_path.read_bytes()).decode("ascii")
    instruction = custom_prompt.strip() if custom_prompt and custom_prompt.strip() else "Transcribe the provided audio verbatim. Return only the transcript text."
    if language:
        instruction += f" The expected language is {language}."
    payload = {
        "model": settings.transcription_model,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": instruction},
                {"type": "input_audio", "input_audio": {"data": audio, "format": "mp3"}},
            ],
        }],
    }
    request = urllib.request.Request(
        settings.transcription_api_endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {settings.transcription_api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=300) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise AppError("TRANSCRIPTION_RESPONSE_TOO_LARGE", "The transcription response exceeded the allowed size.", 502)
            data: dict[str, Any] = json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise AppError("TRANSCRIPTION_PROVIDER_ERROR", "The transcription provider rejected the request.", 502, retryable=exc.code >= 500 or exc.code == 429, details={"provider_status": exc.code}) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise AppError("TRANSCRIPTION_PROVIDER_UNAVAILABLE", "The transcription provider could not be reached.", 503, retryable=True) from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AppError("TRANSCRIPTION_RESPONSE_INVALID", "The transcription provider returned an invalid response.", 502) from exc

    try:
        text = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise AppError("TRANSCRIPTION_RESPONSE_INVALID", "The transcription provider response did not contain transcript text.", 502) from exc
    if not isinstance(text, str) or not text.strip():
        raise AppError("TRANSCRIPTION_EMPTY", "The transcription provider returned an empty transcript.", 502, retryable=True)
    return text.strip()

def _transcribe_segment(audio_path: Path, language: str | None, custom_prompt: str | None = None) -> str:
    settings = get_settings()
    if settings.gemini_api_key:
        try:
            return _transcribe_gemini(audio_path, language, custom_prompt)
        except AppError:
            # Retain the existing compatible provider as an operational fallback.
            if not settings.transcription_api_endpoint or not settings.transcription_api_key:
                raise
    if settings.transcription_api_endpoint and settings.transcription_api_key:
        return _transcribe_segment_fallback(audio_path, language, custom_prompt)
    raise AppError("TRANSCRIPTION_NOT_CONFIGURED", "Configure GEMINI_API_KEY or a fallback transcription endpoint and key.", 503)


def _transcribe_with_retries(audio_path: Path, language: str | None, custom_prompt: str | None = None) -> str:
    attempts = max(1, get_settings().transcription_max_retries)
    for attempt in range(attempts):
        try:
            return _transcribe_segment(audio_path, language, custom_prompt)
        except AppError as exc:
            if not exc.retryable or attempt + 1 == attempts:
                raise
            time.sleep(min(20, 2 ** attempt) + random.uniform(0, 0.5))
    raise AppError("TRANSCRIPTION_FAILED", "Transcription failed after retries.", 502)


def _transcribe_file(
    normalized_path: Path,
    duration_seconds: float,
    language: str | None,
    progress_callback=None,
    custom_prompt: str | None = None,
    quality_callback=None,
) -> tuple[str, int]:
    settings = get_settings()
    segment_seconds = settings.transcription_segment_seconds
    if segment_seconds < 60 or segment_seconds > 1800:
        raise AppError("INVALID_TRANSCRIPTION_CONFIG", "Transcription segment length must be 60-1800 seconds.", 500)
    count = max(1, int((duration_seconds + segment_seconds - 1) // segment_seconds))
    if count > MAX_SEGMENTS:
        raise AppError("MEDIA_TOO_LONG", "Media exceeds the supported transcription segment count.", 413)

    chunks: list[str] = []
    for index in range(count):
        start = index * segment_seconds
        segment = normalized_path.parent / f"segment-{index:04d}.mp3"
        try:
            subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-ss", str(start), "-t", str(segment_seconds), "-i", str(normalized_path), "-c", "copy", str(segment)],
                check=True,
                capture_output=True,
                timeout=180,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            raise AppError("TRANSCRIPTION_SEGMENT_FAILED", "Audio segment extraction failed.", 422, retryable=True) from exc
        if not segment.exists() or segment.stat().st_size == 0:
            raise AppError("TRANSCRIPTION_SEGMENT_EMPTY", "An audio segment was empty.", 422)
        if progress_callback:
            progress_callback(index + 1, count)
        segment_duration = min(segment_seconds, duration_seconds - start)
        chunk = _transcribe_with_retries(segment, language, custom_prompt)
        segment_warnings = check_transcript_quality(chunk, segment_duration)
        for _ in range(MAX_QUALITY_REPROCESS_ATTEMPTS):
            if not segment_warnings:
                break
            retry_prompt = (custom_prompt.strip() + "\n\n" if custom_prompt and custom_prompt.strip() else "") + (
                "Re-transcribe this audio segment carefully. Check that the transcript covers the entire segment and does not contain accidental repeated phrases. "
                "Preserve repetitions that are genuinely spoken. Return only the transcript."
            )
            chunk = _transcribe_with_retries(segment, language, retry_prompt)
            segment_warnings = check_transcript_quality(chunk, segment_duration)
        chunks.append(chunk)
        if quality_callback:
            quality_callback(index + 1, segment_warnings)
    return "\n\n".join(chunks), count


async def transcribe_file(
    normalized_path: Path,
    duration_seconds: float,
    language: str | None,
    progress_callback=None,
    custom_prompt: str | None = None,
    quality_callback=None,
) -> tuple[str, int]:
    return await asyncio.to_thread(_transcribe_file, normalized_path, duration_seconds, language, progress_callback, custom_prompt, quality_callback)

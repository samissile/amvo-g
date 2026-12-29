"""Gemini-first transcription with an OpenAI-compatible fallback provider."""

import asyncio
import base64
import json
import logging
import random
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from app.core.config import DEFAULT_SEGMENT_TRANSCRIPTION_TIMEOUT_SECONDS, get_settings
from app.core.errors import AppError


logger = logging.getLogger(__name__)


MAX_SEGMENTS = 300
MAX_RESPONSE_BYTES = 20 * 1024 * 1024
MAX_QUALITY_REPROCESS_ATTEMPTS = 2
MIN_RECOVERY_SEGMENT_SECONDS = 30
MAX_RECOVERY_SPLIT_DEPTH = 8
OUTPUT_LIMIT_FINISH_REASONS = frozenset({"MAX_TOKENS", "LENGTH", "length"})
SEGMENT_TIMEOUT_CODE = "TRANSCRIPTION_SEGMENT_TIMEOUT"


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


def _has_repetition_loop(warnings: list[dict[str, str]]) -> bool:
    return any(warning.get("code") == "repeated_phrase" for warning in warnings)


def _quality_retry_prompt(custom_prompt: str | None) -> str:
    prefix = custom_prompt.strip() + "\n\n" if custom_prompt and custom_prompt.strip() else ""
    return prefix + (
        "Re-transcribe this audio segment carefully. Check that the transcript covers the entire segment and does not contain accidental repeated phrases. "
        "Preserve repetitions that are genuinely spoken. Return only the transcript."
    )


def _segment_timeout_seconds() -> float:
    timeout_seconds = float(getattr(get_settings(), "transcription_segment_timeout_seconds", DEFAULT_SEGMENT_TRANSCRIPTION_TIMEOUT_SECONDS))
    if timeout_seconds <= 0:
        raise AppError("INVALID_TRANSCRIPTION_CONFIG", "Transcription segment timeout must be positive.", 500)
    return timeout_seconds


def _timeout_error() -> AppError:
    timeout_seconds = _segment_timeout_seconds()
    return AppError(
        SEGMENT_TIMEOUT_CODE,
        f"A transcription segment exceeded the {timeout_seconds:g}-second time limit.",
        504,
        retryable=False,
        details={"timeout_seconds": timeout_seconds},
    )


def _request_timeout(deadline: float | None) -> float:
    if deadline is None:
        return _segment_timeout_seconds()
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _timeout_error()
    return remaining


def _is_timeout_reason(reason: Any) -> bool:
    if isinstance(reason, TimeoutError):
        return True
    return "timed out" in str(reason).lower()


def _raise_if_deadline_exceeded(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise _timeout_error()


def _skipped_segment_text(segment_number: int, timeout_seconds: float) -> str:
    return (
        f"[Segment {segment_number} skipped: transcription exceeded the "
        f"{timeout_seconds:g}-second time limit.]"
    )


def _skipped_segment_warning(timeout_seconds: float) -> dict[str, str]:
    return {
        "code": "segment_timeout",
        "severity": "warning",
        "message": (
            f"This segment exceeded the {timeout_seconds:g}-second transcription "
            "time limit and was skipped."
        ),
    }


def _raise_if_output_limited(finish_reason: str | None) -> None:
    if finish_reason in OUTPUT_LIMIT_FINISH_REASONS:
        raise AppError(
            "TRANSCRIPTION_OUTPUT_LIMIT",
            "The transcription provider stopped because it reached the output token limit.",
            502,
            details={"finish_reason": finish_reason},
        )


def _transcribe_gemini(audio_path: Path, language: str | None, custom_prompt: str | None = None, deadline: float | None = None) -> str:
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
    timeout = _request_timeout(deadline)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise AppError("TRANSCRIPTION_RESPONSE_TOO_LARGE", "The transcription response exceeded the allowed size.", 502)
            data: dict[str, Any] = json.loads(raw.decode("utf-8"))
        _raise_if_deadline_exceeded(deadline)
    except urllib.error.HTTPError as exc:
        raise AppError("TRANSCRIPTION_PROVIDER_ERROR", "The Gemini transcription provider rejected the request.", 502, retryable=exc.code >= 500 or exc.code == 429, details={"provider_status": exc.code}) from exc
    except TimeoutError as exc:
        raise _timeout_error() from exc
    except urllib.error.URLError as exc:
        if _is_timeout_reason(exc.reason):
            raise _timeout_error() from exc
        raise AppError("TRANSCRIPTION_PROVIDER_UNAVAILABLE", "The Gemini transcription provider could not be reached.", 503, retryable=True) from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AppError("TRANSCRIPTION_RESPONSE_INVALID", "The Gemini transcription provider returned an invalid response.", 502) from exc
    try:
        candidate = data["candidates"][0]
        finish_reason = candidate.get("finishReason")
    except (KeyError, IndexError, TypeError) as exc:
        raise AppError("TRANSCRIPTION_RESPONSE_INVALID", "The Gemini response did not contain transcript text.", 502) from exc
    _raise_if_output_limited(finish_reason)
    try:
        text = "".join(part["text"] for part in candidate["content"]["parts"] if "text" in part)
    except (KeyError, IndexError, TypeError) as exc:
        raise AppError("TRANSCRIPTION_RESPONSE_INVALID", "The Gemini response did not contain transcript text.", 502) from exc
    if not text.strip():
        raise AppError("TRANSCRIPTION_EMPTY", "The Gemini provider returned an empty transcript.", 502, retryable=True)
    return text.strip()


def _transcribe_segment_fallback(audio_path: Path, language: str | None, custom_prompt: str | None = None, deadline: float | None = None) -> str:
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
    timeout = _request_timeout(deadline)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise AppError("TRANSCRIPTION_RESPONSE_TOO_LARGE", "The transcription response exceeded the allowed size.", 502)
            data: dict[str, Any] = json.loads(raw.decode("utf-8"))
        _raise_if_deadline_exceeded(deadline)
    except urllib.error.HTTPError as exc:
        raise AppError("TRANSCRIPTION_PROVIDER_ERROR", "The transcription provider rejected the request.", 502, retryable=exc.code >= 500 or exc.code == 429, details={"provider_status": exc.code}) from exc
    except TimeoutError as exc:
        raise _timeout_error() from exc
    except urllib.error.URLError as exc:
        if _is_timeout_reason(exc.reason):
            raise _timeout_error() from exc
        raise AppError("TRANSCRIPTION_PROVIDER_UNAVAILABLE", "The transcription provider could not be reached.", 503, retryable=True) from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AppError("TRANSCRIPTION_RESPONSE_INVALID", "The transcription provider returned an invalid response.", 502) from exc

    try:
        choice = data["choices"][0]
        finish_reason = choice.get("finish_reason")
    except (KeyError, IndexError, TypeError) as exc:
        raise AppError("TRANSCRIPTION_RESPONSE_INVALID", "The transcription provider response did not contain transcript text.", 502) from exc
    _raise_if_output_limited(finish_reason)
    try:
        text = choice["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise AppError("TRANSCRIPTION_RESPONSE_INVALID", "The transcription provider response did not contain transcript text.", 502) from exc
    if not isinstance(text, str) or not text.strip():
        raise AppError("TRANSCRIPTION_EMPTY", "The transcription provider returned an empty transcript.", 502, retryable=True)
    return text.strip()

def _transcribe_segment(audio_path: Path, language: str | None, custom_prompt: str | None = None, deadline: float | None = None) -> str:
    settings = get_settings()
    if settings.gemini_api_key:
        try:
            return _transcribe_gemini(audio_path, language, custom_prompt, deadline=deadline)
        except AppError as exc:
            # Output-limit failures need a shorter audio slice, not the same clip on the fallback provider.
            if exc.code in {"TRANSCRIPTION_OUTPUT_LIMIT", SEGMENT_TIMEOUT_CODE}:
                raise
            # Retain the existing compatible provider as an operational fallback.
            if not settings.transcription_api_endpoint or not settings.transcription_api_key:
                raise
            _raise_if_deadline_exceeded(deadline)
    if settings.transcription_api_endpoint and settings.transcription_api_key:
        return _transcribe_segment_fallback(audio_path, language, custom_prompt, deadline=deadline)
    raise AppError("TRANSCRIPTION_NOT_CONFIGURED", "Configure GEMINI_API_KEY or a fallback transcription endpoint and key.", 503)


def _transcribe_with_retries(audio_path: Path, language: str | None, custom_prompt: str | None = None, deadline: float | None = None) -> str:
    attempts = max(1, get_settings().transcription_max_retries)
    for attempt in range(attempts):
        try:
            _raise_if_deadline_exceeded(deadline)
            return _transcribe_segment(audio_path, language, custom_prompt, deadline=deadline)
        except AppError as exc:
            if exc.code == SEGMENT_TIMEOUT_CODE or not exc.retryable or attempt + 1 == attempts:
                raise
            sleep_for = min(20, 2 ** attempt) + random.uniform(0, 0.5)
            if deadline is not None and time.monotonic() + sleep_for >= deadline:
                raise _timeout_error() from exc
            time.sleep(sleep_for)
    raise AppError("TRANSCRIPTION_FAILED", "Transcription failed after retries.", 502)


def _extract_audio_segment(normalized_path: Path, start: float, duration: float, destination: Path) -> None:
    try:
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-ss", str(start), "-t", str(duration), "-i", str(normalized_path), "-c", "copy", str(destination)],
            check=True,
            capture_output=True,
            timeout=180,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise AppError("TRANSCRIPTION_SEGMENT_FAILED", "Audio segment extraction failed.", 422, retryable=True) from exc
    if not destination.exists() or destination.stat().st_size == 0:
        raise AppError("TRANSCRIPTION_SEGMENT_EMPTY", "An audio segment was empty.", 422)


def _can_split_segment(duration_seconds: float, depth: int) -> bool:
    return duration_seconds > MIN_RECOVERY_SEGMENT_SECONDS and depth < MAX_RECOVERY_SPLIT_DEPTH


def _transcribe_checked_segment(
    audio_path: Path,
    duration_seconds: float,
    language: str | None,
    custom_prompt: str | None,
    deadline: float | None = None,
) -> tuple[str, list[dict[str, str]]]:
    chunk = _transcribe_with_retries(audio_path, language, custom_prompt, deadline=deadline)
    warnings = check_transcript_quality(chunk, duration_seconds)
    retry_prompt = _quality_retry_prompt(custom_prompt)
    for _ in range(MAX_QUALITY_REPROCESS_ATTEMPTS):
        if not warnings:
            break
        _raise_if_deadline_exceeded(deadline)
        chunk = _transcribe_with_retries(audio_path, language, retry_prompt, deadline=deadline)
        warnings = check_transcript_quality(chunk, duration_seconds)
    return chunk, warnings


def _transcribe_audio_range(
    normalized_path: Path,
    start: float,
    duration_seconds: float,
    language: str | None,
    custom_prompt: str | None,
    segment_name: str,
    depth: int = 0,
    already_extracted: bool = False,
    deadline: float | None = None,
) -> tuple[str, list[dict[str, str]]]:
    segment = normalized_path.parent / segment_name
    if not already_extracted:
        _extract_audio_segment(normalized_path, start, duration_seconds, segment)
    try:
        chunk, warnings = _transcribe_checked_segment(segment, duration_seconds, language, custom_prompt, deadline=deadline)
    except AppError as exc:
        if exc.code == SEGMENT_TIMEOUT_CODE:
            raise
        if exc.code == "TRANSCRIPTION_OUTPUT_LIMIT" and _can_split_segment(duration_seconds, depth):
            _raise_if_deadline_exceeded(deadline)
            return _split_and_transcribe_range(
                normalized_path, start, duration_seconds, language, custom_prompt, segment_name, depth, deadline
            )
        if exc.code == "TRANSCRIPTION_OUTPUT_LIMIT":
            raise AppError(
                "TRANSCRIPTION_OUTPUT_LIMIT",
                "A transcription segment hit the output token limit and could not be recovered by splitting.",
                502,
                details=exc.details,
            ) from exc
        raise

    if _has_repetition_loop(warnings) and _can_split_segment(duration_seconds, depth):
        _raise_if_deadline_exceeded(deadline)
        return _split_and_transcribe_range(
            normalized_path, start, duration_seconds, language, custom_prompt, segment_name, depth, deadline
        )
    if _has_repetition_loop(warnings):
        raise AppError(
            "TRANSCRIPTION_LOOP_DETECTED",
            "A transcription segment remained in a repetition loop after retries and splitting.",
            502,
        )
    return chunk, warnings


def _split_and_transcribe_range(
    normalized_path: Path,
    start: float,
    duration_seconds: float,
    language: str | None,
    custom_prompt: str | None,
    segment_name: str,
    depth: int,
    deadline: float | None = None,
) -> tuple[str, list[dict[str, str]]]:
    first_duration = duration_seconds / 2
    second_duration = duration_seconds - first_duration
    stem = Path(segment_name).stem
    first_text, first_warnings = _transcribe_audio_range(
        normalized_path,
        start,
        first_duration,
        language,
        custom_prompt,
        f"{stem}-d{depth + 1}-a.mp3",
        depth + 1,
        deadline=deadline,
    )
    second_text, second_warnings = _transcribe_audio_range(
        normalized_path,
        start + first_duration,
        second_duration,
        language,
        custom_prompt,
        f"{stem}-d{depth + 1}-b.mp3",
        depth + 1,
        deadline=deadline,
    )
    return f"{first_text}\n{second_text}".strip(), first_warnings + second_warnings


def _transcribe_file(
    normalized_path: Path,
    duration_seconds: float,
    language: str | None,
    progress_callback=None,
    custom_prompt: str | None = None,
    quality_callback=None,
    job_id: str | None = None,
    completed_chunks: dict[int, str] | None = None,
    segment_complete_callback=None,
    should_stop=None,
) -> tuple[str, int]:
    settings = get_settings()
    segment_seconds = settings.transcription_segment_seconds
    timeout_seconds = _segment_timeout_seconds()
    if segment_seconds < 60 or segment_seconds > 1800:
        raise AppError("INVALID_TRANSCRIPTION_CONFIG", "Transcription segment length must be 60-1800 seconds.", 500)
    count = max(1, int((duration_seconds + segment_seconds - 1) // segment_seconds))
    if count > MAX_SEGMENTS:
        raise AppError("MEDIA_TOO_LONG", "Media exceeds the supported transcription segment count.", 413)

    completed_chunks = completed_chunks or {}
    chunks: list[str] = []
    for index in range(count):
        if should_stop and should_stop():
            break
        if index in completed_chunks:
            chunks.append(completed_chunks[index])
            continue
        start = index * segment_seconds
        segment_duration = min(segment_seconds, duration_seconds - start)
        segment_name = f"segment-{index:04d}.mp3"
        logger.info("Transcription segment start job_id=%s segment=%s total=%s", job_id, index + 1, count)
        _extract_audio_segment(normalized_path, start, segment_duration, normalized_path.parent / segment_name)
        if progress_callback:
            progress_callback(index + 1, count)
        for attempt in range(1, 3):
            try:
                chunk, segment_warnings = _transcribe_audio_range(
                    normalized_path,
                    start,
                    segment_duration,
                    language,
                    custom_prompt,
                    segment_name,
                    already_extracted=True,
                    deadline=time.monotonic() + timeout_seconds,
                )
                break
            except AppError as exc:
                if exc.code != SEGMENT_TIMEOUT_CODE:
                    raise
                logger.warning(
                    "Transcription segment timed out; retrying once job_id=%s segment=%s total=%s",
                    job_id,
                    index + 1,
                    count,
                )
        else:
            chunk = _skipped_segment_text(index + 1, timeout_seconds)
            segment_warnings = [_skipped_segment_warning(timeout_seconds)]
        chunks.append(chunk)
        if quality_callback:
            quality_callback(index + 1, segment_warnings)
        if segment_complete_callback:
            segment_complete_callback(index + 1, chunk, segment_warnings)
        logger.info("Transcription segment finish job_id=%s segment=%s total=%s", job_id, index + 1, count)
    return "\n\n".join(chunks), count


async def transcribe_file(
    normalized_path: Path,
    duration_seconds: float,
    language: str | None,
    progress_callback=None,
    custom_prompt: str | None = None,
    quality_callback=None,
    job_id: str | None = None,
    completed_chunks: dict[int, str] | None = None,
    segment_complete_callback=None,
    should_stop=None,
) -> tuple[str, int]:
    return await asyncio.to_thread(
        _transcribe_file,
        normalized_path,
        duration_seconds,
        language,
        progress_callback,
        custom_prompt,
        quality_callback,
        job_id,
        completed_chunks,
        segment_complete_callback,
        should_stop,
    )

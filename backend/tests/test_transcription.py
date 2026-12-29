import json
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.core.config import DEFAULT_SEGMENT_TRANSCRIPTION_TIMEOUT_SECONDS, Settings, get_settings
from app.core.errors import AppError
from app.core import transcription


LOOPING_TEXT = "正常內容。" + ("係啊，你係咪好細心啊？" * 20)
GOOD_FIRST_HALF = "前半段係正常演講內容，冇循環。"
GOOD_SECOND_HALF = "後半段繼續講領導力同團隊。"
GENUINE_REPETITION = "好，好，好。我哋繼續。拍手，拍手。"


def _settings(**overrides):
    values = {
        "transcription_segment_seconds": 300,
        "transcription_segment_timeout_seconds": DEFAULT_SEGMENT_TRANSCRIPTION_TIMEOUT_SECONDS,
        "transcription_max_retries": 1,
        "gemini_api_key": "test-gemini-key",
        "gemini_transcription_model": "gemini-2.5-flash",
        "transcription_api_endpoint": None,
        "transcription_api_key": None,
        "transcription_model": "gemini-2.5-flash",
    }
    values.update(overrides)
    return MagicMock(**values)


def _write_normalized(tmp_path: Path) -> Path:
    normalized = tmp_path / "normalized.mp3"
    normalized.write_bytes(b"fake-normalized-audio")
    return normalized


def _ffmpeg_recorder(extracted: dict[str, dict[str, float]]):
    def fake_run(command, check=True, capture_output=True, timeout=180):
        assert command[0] == "ffmpeg"
        assert command[command.index("-c") + 1] == "copy"
        assert "-ar" not in command
        assert "-ac" not in command
        assert "-b:a" not in command
        destination = Path(command[-1])
        start = float(command[command.index("-ss") + 1])
        duration = float(command[command.index("-t") + 1])
        destination.write_bytes(b"segment-bytes")
        extracted[destination.name] = {"start": start, "duration": duration}
        return MagicMock(returncode=0)

    return fake_run


def test_segment_extraction_stream_copies_normalized_audio(tmp_path):
    normalized = _write_normalized(tmp_path)
    destination = tmp_path / "segment-0000.mp3"
    captured: dict[str, list[str]] = {}

    def fake_run(command, check=True, capture_output=True, timeout=180):
        captured["command"] = command
        destination.write_bytes(b"segment-bytes")
        return MagicMock(returncode=0)

    with patch.object(transcription.subprocess, "run", side_effect=fake_run):
        transcription._extract_audio_segment(normalized, 12.5, 30, destination)

    command = captured["command"]
    assert command[0] == "ffmpeg"
    assert command[command.index("-c") + 1] == "copy"
    assert "-ar" not in command
    assert "-ac" not in command
    assert "-b:a" not in command
    assert destination.read_bytes() == b"segment-bytes"


def test_default_transcription_segment_seconds_is_halved(monkeypatch):
    monkeypatch.delenv("TRANSCRIPTION_SEGMENT_SECONDS", raising=False)
    get_settings.cache_clear()
    assert Settings.from_environment().transcription_segment_seconds == 300
    sample = Path(__file__).resolve().parents[1] / "env.sample"
    assert "TRANSCRIPTION_SEGMENT_SECONDS=300" in sample.read_text(encoding="utf-8")
        assert Settings.from_environment().transcription_segment_timeout_seconds == 20
    assert "TRANSCRIPTION_SEGMENT_TIMEOUT_SECONDS=20" in sample.read_text(encoding="utf-8")
    get_settings.cache_clear()


def test_quality_checker_flags_saved_repetition_loops():
    warnings = transcription.check_transcript_quality(LOOPING_TEXT, 300)
    assert any(warning["code"] == "repeated_phrase" for warning in warnings)
    assert transcription.check_transcript_quality(GENUINE_REPETITION, 120) == []


def test_looping_segment_is_split_and_not_saved(tmp_path):
    normalized = _write_normalized(tmp_path)
    extracted: dict[str, dict[str, float]] = {}
    transcribed: list[tuple[str, float]] = []

    def fake_transcribe(audio_path, language, custom_prompt=None, deadline=None):
        duration = extracted[audio_path.name]["duration"]
        transcribed.append((audio_path.name, duration))
        if duration >= 300:
            return LOOPING_TEXT
        if extracted[audio_path.name]["start"] == 0:
            return GOOD_FIRST_HALF
        return GOOD_SECOND_HALF

    with (
        patch.object(transcription, "get_settings", return_value=_settings()),
        patch.object(transcription.subprocess, "run", side_effect=_ffmpeg_recorder(extracted)),
        patch.object(transcription, "_transcribe_with_retries", side_effect=fake_transcribe),
    ):
        text, count = transcription._transcribe_file(normalized, 300, "zh-HK")

    assert count == 1
    assert LOOPING_TEXT not in text
    assert "係啊，你係咪好細心啊？" not in text
    assert GOOD_FIRST_HALF in text
    assert GOOD_SECOND_HALF in text
    assert extracted["segment-0000.mp3"]["duration"] == 300
    split_durations = sorted(
        info["duration"] for name, info in extracted.items() if name != "segment-0000.mp3"
    )
    assert split_durations == [150.0, 150.0]
    assert any(duration == 300 for _, duration in transcribed)
    assert sum(1 for _, duration in transcribed if duration == 150) == 2


def test_output_token_limit_retries_segment_in_smaller_pieces(tmp_path):
    normalized = _write_normalized(tmp_path)
    extracted: dict[str, dict[str, float]] = {}

    def fake_transcribe(audio_path, language, custom_prompt=None, deadline=None):
        duration = extracted[audio_path.name]["duration"]
        if duration >= 300:
            raise AppError(
                "TRANSCRIPTION_OUTPUT_LIMIT",
                "The transcription provider stopped because it reached the output token limit.",
                502,
            )
        return GOOD_FIRST_HALF if extracted[audio_path.name]["start"] == 0 else GOOD_SECOND_HALF

    with (
        patch.object(transcription, "get_settings", return_value=_settings()),
        patch.object(transcription.subprocess, "run", side_effect=_ffmpeg_recorder(extracted)),
        patch.object(transcription, "_transcribe_with_retries", side_effect=fake_transcribe),
    ):
        text, count = transcription._transcribe_file(normalized, 300, None)

    assert count == 1
    assert text == f"{GOOD_FIRST_HALF}\n{GOOD_SECOND_HALF}"
    assert extracted["segment-0000-d1-a.mp3"] == {"start": 0.0, "duration": 150.0}
    assert extracted["segment-0000-d1-b.mp3"] == {"start": 150.0, "duration": 150.0}


def test_unrecoverable_loop_is_not_saved(tmp_path):
    normalized = _write_normalized(tmp_path)
    extracted: dict[str, dict[str, float]] = {}

    with (
        patch.object(transcription, "get_settings", return_value=_settings(transcription_segment_seconds=60)),
        patch.object(transcription.subprocess, "run", side_effect=_ffmpeg_recorder(extracted)),
        patch.object(transcription, "_transcribe_with_retries", return_value=LOOPING_TEXT),
        pytest.raises(AppError) as error,
    ):
        transcription._transcribe_file(normalized, 40, None)

    assert error.value.code == "TRANSCRIPTION_LOOP_DETECTED"
    assert min(info["duration"] for info in extracted.values()) <= transcription.MIN_RECOVERY_SEGMENT_SECONDS


def test_gemini_max_tokens_is_treated_as_output_limit(tmp_path):
    audio_path = tmp_path / "segment.mp3"
    audio_path.write_bytes(b"audio")
    payload = {
        "candidates": [{
            "finishReason": "MAX_TOKENS",
            "content": {"parts": [{"text": LOOPING_TEXT}]},
        }]
    }
    response = MagicMock()
    response.read.return_value = json.dumps(payload).encode("utf-8")
    response.__enter__.return_value = response
    response.__exit__.return_value = False

    with (
        patch.object(transcription, "get_settings", return_value=_settings()),
        patch.object(transcription.urllib.request, "urlopen", return_value=response),
        pytest.raises(AppError) as error,
    ):
        transcription._transcribe_gemini(audio_path, "zh-HK")

    assert error.value.code == "TRANSCRIPTION_OUTPUT_LIMIT"


def test_output_limit_does_not_fall_back_to_same_segment(tmp_path):
    audio_path = tmp_path / "segment.mp3"
    audio_path.write_bytes(b"audio")
    with (
        patch.object(
            transcription,
            "get_settings",
            return_value=_settings(
                transcription_api_endpoint="https://provider.example/v1/chat/completions",
                transcription_api_key="fallback-key",
            ),
        ),
        patch.object(
            transcription,
            "_transcribe_gemini",
            side_effect=AppError("TRANSCRIPTION_OUTPUT_LIMIT", "limit", 502),
        ),
        patch.object(transcription, "_transcribe_segment_fallback") as fallback,
        pytest.raises(AppError) as error,
    ):
        transcription._transcribe_segment(audio_path, None)

    assert error.value.code == "TRANSCRIPTION_OUTPUT_LIMIT"
    fallback.assert_not_called()


def test_default_segment_length_splits_long_audio_into_300_second_pieces(tmp_path):
    normalized = _write_normalized(tmp_path)
    extracted: dict[str, dict[str, float]] = {}

    with (
        patch.object(transcription, "get_settings", return_value=_settings()),
        patch.object(transcription.subprocess, "run", side_effect=_ffmpeg_recorder(extracted)),
        patch.object(transcription, "_transcribe_with_retries", return_value=GOOD_FIRST_HALF),
    ):
        text, count = transcription._transcribe_file(normalized, 600, None)

    assert count == 2
    assert extracted["segment-0000.mp3"] == {"start": 0.0, "duration": 300.0}
    assert extracted["segment-0001.mp3"] == {"start": 300.0, "duration": 300.0}
    assert text == f"{GOOD_FIRST_HALF}\n\n{GOOD_FIRST_HALF}"


def test_retry_resumes_from_next_unfinished_segment(tmp_path):
    normalized = _write_normalized(tmp_path)
    extracted: dict[str, dict[str, float]] = {}
    transcribed: list[str] = []
    finished: list[int] = []

    def fake_transcribe(audio_path, language, custom_prompt=None, deadline=None):
        transcribed.append(audio_path.name)
        return GOOD_SECOND_HALF

    with (
        patch.object(transcription, "get_settings", return_value=_settings()),
        patch.object(transcription.subprocess, "run", side_effect=_ffmpeg_recorder(extracted)),
        patch.object(transcription, "_transcribe_with_retries", side_effect=fake_transcribe),
    ):
        text, count = transcription._transcribe_file(
            normalized,
            600,
            None,
            job_id="job-resume",
            completed_chunks={0: GOOD_FIRST_HALF},
            segment_complete_callback=lambda current, chunk, warnings: finished.append(current),
        )

    assert count == 2
    assert text == f"{GOOD_FIRST_HALF}\n\n{GOOD_SECOND_HALF}"
    assert "segment-0000.mp3" not in extracted
    assert extracted["segment-0001.mp3"] == {"start": 300.0, "duration": 300.0}
    assert transcribed == ["segment-0001.mp3"]
    assert finished == [2]


def _gemini_response(text: str):
    payload = {
        "candidates": [{
            "finishReason": "STOP",
            "content": {"parts": [{"text": text}]},
        }]
    }
    response = MagicMock()
    response.read.return_value = json.dumps(payload).encode("utf-8")
    response.__enter__.return_value = response
    response.__exit__.return_value = False
    return response


def test_slow_segment_timeout_retries_once_then_skips(tmp_path):
    normalized = _write_normalized(tmp_path)
    extracted: dict[str, dict[str, float]] = {}
    persisted: list[tuple[int, str, list[dict[str, str]]]] = []
    warnings_seen: list[tuple[int, list[dict[str, str]]]] = []
    timeouts: list[float] = []
    calls = {"count": 0}

    def fake_urlopen(request, timeout=None):
        calls["count"] += 1
        timeouts.append(timeout)
                if calls["count"] <= 2:
            time.sleep(0.08)
            return _gemini_response(GOOD_FIRST_HALF)
        return _gemini_response(GOOD_SECOND_HALF)

    with (
        patch.object(
            transcription,
            "get_settings",
            return_value=_settings(transcription_segment_timeout_seconds=0.05, transcription_max_retries=3),
        ),
        patch.object(transcription.subprocess, "run", side_effect=_ffmpeg_recorder(extracted)),
        patch.object(transcription.urllib.request, "urlopen", side_effect=fake_urlopen),
    ):
        text, count = transcription._transcribe_file(
            normalized,
            600,
            None,
            job_id="job-timeout",
            quality_callback=lambda current, warnings: warnings_seen.append((current, warnings)),
            segment_complete_callback=lambda current, chunk, warnings: persisted.append((current, chunk, warnings)),
        )

    skipped = transcription._skipped_segment_text(1, 0.05)
    assert count == 2
    assert skipped in text
    assert GOOD_FIRST_HALF not in text
    assert GOOD_SECOND_HALF in text
        assert calls["count"] == 3
    assert timeouts[0] <= 0.05
    assert timeouts[1] <= 0.05
    assert persisted[0][0] == 1
    assert persisted[0][1] == skipped
    assert persisted[0][2][0]["code"] == "segment_timeout"
    assert persisted[1][1] == GOOD_SECOND_HALF
    assert warnings_seen[0][0] == 1
    assert warnings_seen[0][1][0]["code"] == "segment_timeout"
    assert "segment-0001.mp3" in extracted


def test_gemini_http_timeout_uses_remaining_segment_budget(tmp_path):
    audio_path = tmp_path / "segment.mp3"
    audio_path.write_bytes(b"audio")
    captured: dict[str, float] = {}

    def fake_urlopen(request, timeout=None):
        captured["timeout"] = timeout
        return _gemini_response(GOOD_FIRST_HALF)

    deadline = time.monotonic() + 4.5
    with (
        patch.object(transcription, "get_settings", return_value=_settings()),
        patch.object(transcription.urllib.request, "urlopen", side_effect=fake_urlopen),
    ):
        text = transcription._transcribe_gemini(audio_path, None, deadline=deadline)

    assert text == GOOD_FIRST_HALF
    assert 0 < captured["timeout"] <= 4.5


def test_segment_timeout_does_not_retry_or_fall_back(tmp_path):
    audio_path = tmp_path / "segment.mp3"
    audio_path.write_bytes(b"audio")
    with (
        patch.object(
            transcription,
            "get_settings",
            return_value=_settings(
                transcription_max_retries=3,
                transcription_api_endpoint="https://provider.example/v1/chat/completions",
                transcription_api_key="fallback-key",
            ),
        ),
        patch.object(transcription.urllib.request, "urlopen", side_effect=TimeoutError("timed out")) as urlopen,
        patch.object(transcription.time, "sleep") as sleeper,
        pytest.raises(AppError) as error,
    ):
        transcription._transcribe_with_retries(audio_path, None, deadline=time.monotonic() + 1)

    assert error.value.code == "TRANSCRIPTION_SEGMENT_TIMEOUT"
    assert urlopen.call_count == 1
    sleeper.assert_not_called()


def test_resume_does_not_rerun_persisted_timed_out_segment(tmp_path):
    normalized = _write_normalized(tmp_path)
    extracted: dict[str, dict[str, float]] = {}
    skipped = transcription._skipped_segment_text(1, DEFAULT_SEGMENT_TRANSCRIPTION_TIMEOUT_SECONDS)

    with (
        patch.object(transcription, "get_settings", return_value=_settings()),
        patch.object(transcription.subprocess, "run", side_effect=_ffmpeg_recorder(extracted)),
        patch.object(transcription, "_transcribe_with_retries", return_value=GOOD_SECOND_HALF),
    ):
        text, count = transcription._transcribe_file(
            normalized,
            600,
            None,
            completed_chunks={0: skipped},
        )

    assert count == 2
    assert text == f"{skipped}\n\n{GOOD_SECOND_HALF}"
    assert "segment-0000.mp3" not in extracted
    assert extracted["segment-0001.mp3"] == {"start": 300.0, "duration": 300.0}


def test_all_segments_timed_out_still_returns_transcript_placeholders(tmp_path):
    normalized = _write_normalized(tmp_path)
    extracted: dict[str, dict[str, float]] = {}

    with (
        patch.object(
            transcription,
            "get_settings",
            return_value=_settings(transcription_segment_timeout_seconds=0.05),
        ),
        patch.object(transcription.subprocess, "run", side_effect=_ffmpeg_recorder(extracted)),
        patch.object(transcription.urllib.request, "urlopen", side_effect=TimeoutError("timed out")),
    ):
        text, count = transcription._transcribe_file(normalized, 600, None, job_id="job-all-timeout")

    assert count == 2
    assert transcription._skipped_segment_text(1, 0.05) in text
    assert transcription._skipped_segment_text(2, 0.05) in text
    assert "segment-0000.mp3" in extracted
    assert "segment-0001.mp3" in extracted

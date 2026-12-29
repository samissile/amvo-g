from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core import jobs, storage
from app.core.config import Settings
from app.core.errors import AppError


@pytest.mark.asyncio
@pytest.mark.parametrize("content_type", ["audio/x-m4a", "audio/m4a"])
async def test_create_upload_session_normalizes_m4a_content_type(monkeypatch, content_type):
    firestore = MagicMock()
    blob = MagicMock()
    monkeypatch.setattr(storage, "_bucket", lambda: MagicMock(blob=lambda _: blob))
    monkeypatch.setattr(storage, "get_firestore_client", lambda: firestore)
    signed_url = MagicMock(return_value="https://example.com/upload")
    monkeypatch.setattr(storage, "_signed_url", signed_url)

    result = await storage.create_upload_session("user-1", "recording.m4a", content_type, 1234)

    saved_document = firestore.collection.return_value.document.return_value.set.call_args.args[0]
    signed_url.assert_called_once_with(
        blob,
        "PUT",
        "audio/mp4",
        headers={"x-goog-content-length-range": "1,1234"},
    )
    assert saved_document["content_type"] == "audio/mp4"
    assert result["headers"] == {"Content-Type": "audio/mp4", "x-goog-content-length-range": "1,1234"}
    assert result["upload_url"] == "https://example.com/upload"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filename", "content_type", "display_name", "object_segment"),
    [
        ("會議錄音.m4a", "audio/mp4", "會議錄音.m4a", "_.m4a"),
        ("客户访谈 2026.wav", "audio/wav", "客户访谈 2026.wav", "_2026.wav"),
        ("meeting.m4a", "audio/mp4", "meeting.m4a", "meeting.m4a"),
        ("../../會議錄音.m4a", "audio/mp4", "會議錄音.m4a", "_.m4a"),
    ],
)
async def test_upload_preserves_display_filename_through_job_creation(
    monkeypatch, filename, content_type, display_name, object_segment
):
    firestore = MagicMock()
    collections = {name: MagicMock() for name in ("upload_sessions", "media_assets", "jobs", "user_settings")}
    firestore.collection.side_effect = collections.__getitem__
    blob = MagicMock(size=1234, content_type=content_type)
    bucket = MagicMock()
    bucket.blob.return_value = blob
    monkeypatch.setattr(storage, "_bucket", lambda: bucket)
    monkeypatch.setattr(storage, "get_firestore_client", lambda: firestore)
    monkeypatch.setattr(storage, "_signed_url", lambda *args, **kwargs: "https://example.com/upload")

    upload = await storage.create_upload_session("user-1", filename, content_type, 1234)

    session_ref = collections["upload_sessions"].document.return_value
    session = session_ref.set.call_args.args[0]
    assert session["filename"] == display_name
    expected_path = f"users/user-1/uploads/{upload['session_id']}/{object_segment}"
    assert session["object_name"] == upload["object_name"] == expected_path
    bucket.blob.assert_called_once_with(expected_path)
    session_ref.get.return_value.exists = True
    session_ref.get.return_value.to_dict.return_value = session

    media = await storage.confirm_upload("user-1", upload["session_id"])

    media_ref = collections["media_assets"].document.return_value
    saved_ref, saved_media = firestore.batch.return_value.set.call_args.args
    assert saved_ref is media_ref
    assert media["filename"] == saved_media["filename"] == display_name
    assert media["object_name"] == expected_path
    media_ref.get.return_value.exists = True
    media_ref.get.return_value.to_dict.return_value = saved_media

    monkeypatch.setattr(jobs, "get_firestore_client", lambda: firestore)
    monkeypatch.setattr(jobs, "enqueue_job", AsyncMock())
    monkeypatch.setattr(jobs, "_conditional_update", lambda reference, updates: updates)
    job = await jobs.create_job("user-1", media["media_id"], "transcription", None, None, None)

    saved_ref, saved_job = firestore.batch.return_value.set.call_args.args
    assert saved_ref is collections["jobs"].document.return_value
    assert job["filename"] == saved_job["filename"] == display_name


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("folder\\nested\\  測\n試\x00 (2026)！\r.m4a  ", "測試 (2026)！.m4a"),
        ("\x00\x7f", "_"),
        ("folder/  ", "media-upload"),
        ("錄" * 256, "錄" * 255),
    ],
)
def test_display_filename_cleanup(filename, expected):
    assert storage._display_filename(filename, storage._safe_filename(filename)) == expected


@pytest.mark.parametrize("size_bytes", [0, storage.MAX_UPLOAD_BYTES + 1])
def test_invalid_upload_size_still_returns_413(size_bytes):
    with pytest.raises(AppError) as error:
        storage._validate_upload_request("meeting.m4a", "audio/mp4", size_bytes)

    assert error.value.code == "MEDIA_TOO_LARGE"
    assert error.value.status_code == 413


def test_unsupported_upload_content_type_still_returns_415():
    with pytest.raises(AppError) as error:
        storage._validate_upload_request("document.pdf", "application/pdf", 1234)

    assert error.value.code == "UNSUPPORTED_MEDIA_TYPE"
    assert error.value.status_code == 415


@pytest.mark.parametrize(
    ("configured_email", "expected_email"),
    [
        (None, "amvo-runner@fluid-acrobat-472604-j1.iam.gserviceaccount.com"),
        ("signer@staging-project.iam.gserviceaccount.com", "signer@staging-project.iam.gserviceaccount.com"),
    ],
)
def test_signed_url_uses_configured_signer(monkeypatch, configured_email, expected_email):
    if configured_email is None:
        monkeypatch.delenv("SIGNING_SERVICE_ACCOUNT_EMAIL", raising=False)
    else:
        monkeypatch.setenv("SIGNING_SERVICE_ACCOUNT_EMAIL", configured_email)

    credentials = MagicMock(token="mock-access-token")
    blob = MagicMock()
    blob.generate_signed_url.return_value = "https://example.com/signed-url"
    with (
        patch.object(storage, "get_settings", side_effect=Settings.from_environment),
        patch.object(storage.google.auth, "default", return_value=(credentials, "test-project")),
    ):
        result = storage._signed_url(blob, "GET")

    credentials.refresh.assert_called_once()
    blob.generate_signed_url.assert_called_once()
    assert blob.generate_signed_url.call_args.kwargs["service_account_email"] == expected_email
    assert result == "https://example.com/signed-url"


def test_signed_put_url_includes_content_length_range(monkeypatch):
    credentials = MagicMock(token="mock-access-token")
    blob = MagicMock()
    blob.generate_signed_url.return_value = "https://example.com/signed-url"
    with (
        patch.object(storage.google.auth, "default", return_value=(credentials, "test-project")),
    ):
        storage._signed_url(blob, "PUT", "audio/mpeg", headers={"x-goog-content-length-range": "1,2048"})

    kwargs = blob.generate_signed_url.call_args.kwargs
    assert kwargs["method"] == "PUT"
    assert kwargs["content_type"] == "audio/mpeg"
    assert kwargs["headers"] == {"x-goog-content-length-range": "1,2048"}
    assert kwargs["version"] == "v4"

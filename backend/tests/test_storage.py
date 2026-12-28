from unittest.mock import MagicMock, patch

import pytest

from app.core import storage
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
    signed_url.assert_called_once_with(blob, "PUT", "audio/mp4")
    assert saved_document["content_type"] == "audio/mp4"
    assert result["headers"] == {"Content-Type": "audio/mp4"}
    assert result["upload_url"] == "https://example.com/upload"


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

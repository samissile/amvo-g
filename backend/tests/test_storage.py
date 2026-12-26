from unittest.mock import MagicMock, patch

import pytest

from app.core import storage
from app.core.config import Settings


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

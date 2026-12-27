from unittest.mock import patch

import pytest

from app.core import firestore
from app.core.config import Settings, get_settings


@pytest.mark.parametrize(
    ("database_id", "expected_database"),
    [
        (None, "(default)"),
        ("", "(default)"),
        ("named-database", "named-database"),
    ],
)
def test_firestore_client_uses_configured_database(monkeypatch, database_id, expected_database):
    if database_id is None:
        monkeypatch.delenv("FIRESTORE_DATABASE_ID", raising=False)
    else:
        monkeypatch.setenv("FIRESTORE_DATABASE_ID", database_id)
    get_settings.cache_clear()
    firestore.get_firestore_client.cache_clear()

    with (
        patch.object(firestore, "get_settings", side_effect=Settings.from_environment),
        patch.object(firestore.firestore, "Client") as client,
    ):
        firestore.get_firestore_client()

    assert client.call_args.kwargs["database"] == expected_database
    firestore.get_firestore_client.cache_clear()
    get_settings.cache_clear()

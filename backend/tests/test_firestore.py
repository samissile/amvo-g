from unittest.mock import MagicMock, patch

import pytest

from app.core import firestore as firestore_module
from app.core.config import get_settings


@pytest.fixture(autouse=True)
def clear_firestore_caches():
    get_settings.cache_clear()
    firestore_module.get_firestore_client.cache_clear()
    yield
    get_settings.cache_clear()
    firestore_module.get_firestore_client.cache_clear()


@pytest.mark.parametrize(
    ("configured_database", "expected_database"),
    [
        (None, "(default)"),
        ("", "(default)"),
        ("named-native-db", "named-native-db"),
    ],
)
def test_firestore_client_uses_configured_database(monkeypatch, configured_database, expected_database):
    monkeypatch.setenv("FIREBASE_PROJECT_ID", "test-project")
    if configured_database is None:
        monkeypatch.delenv("FIRESTORE_DATABASE_ID", raising=False)
    else:
        monkeypatch.setenv("FIRESTORE_DATABASE_ID", configured_database)

    with patch.object(firestore_module.firestore, "Client", return_value=MagicMock()) as client_cls:
        firestore_module.get_firestore_client()

    client_cls.assert_called_once_with(project="test-project", database=expected_database)

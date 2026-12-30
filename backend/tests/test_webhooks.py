import asyncio
from unittest.mock import MagicMock, patch

import pytest

from app.core.agent_auth import ALLOWED_SCOPES, _validate_scopes
from app.core.errors import AppError
from app.core import webhooks


def test_dropped_scopes_are_rejected_for_new_keys():
    assert "transcripts:read" not in ALLOWED_SCOPES
    assert "analysis:write" not in ALLOWED_SCOPES
    assert "webhooks:write" in ALLOWED_SCOPES
    assert "settings:read" in ALLOWED_SCOPES
    assert "settings:write" in ALLOWED_SCOPES
    assert _validate_scopes(["settings:read", "settings:write"]) == frozenset({"settings:read", "settings:write"})
    with pytest.raises(AppError) as error:
        _validate_scopes(["jobs:read", "transcripts:read"])
    assert error.value.code == "INVALID_SCOPE"


def test_existing_keys_may_still_store_dropped_scopes():
    from datetime import datetime, timezone

    from app.core.agent_auth import AgentPrincipal, _serialize_key, require_agent_scope

    serialized = _serialize_key(
        {
            "key_id": "legacy",
            "name": "legacy",
            "scopes": ["jobs:read", "transcripts:read", "analysis:write"],
            "created_at": datetime.now(timezone.utc),
            "expires_at": None,
            "revoked_at": None,
            "last_used_at": None,
            "key_hint": "abc123",
        }
    )
    principal = AgentPrincipal("legacy", "owner", "legacy", frozenset(serialized["scopes"]))
    require_agent_scope(principal, "jobs:read")
    assert "transcripts:read" in principal.scopes
    assert "analysis:write" in principal.scopes


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/hook",
        "https://localhost/hook",
        "https://127.0.0.1/hook",
        "https://10.0.0.8/hook",
        "https://192.168.1.20/hook",
        "https://169.254.169.254/hook",
        "https://[::1]/hook",
    ],
)
def test_webhook_url_rejects_insecure_or_private_targets(url):
    with pytest.raises(AppError) as error:
        webhooks.validate_webhook_url(url)
    assert error.value.code == "INVALID_WEBHOOK_URL"


def test_webhook_url_accepts_public_https_host():
    with patch.object(webhooks.socket, "getaddrinfo", return_value=[(None, None, None, None, ("8.8.8.8", 443))]):
        assert webhooks.validate_webhook_url("https://hooks.example.com/amvo") == "https://hooks.example.com/amvo"


def test_create_webhook_persists_secret_and_lists_without_it():
    store = {}
    client = MagicMock()

    def collection(name):
        coll = MagicMock()

        def document(doc_id=None):
            ref = MagicMock()

            def set_doc(data):
                store[data["webhook_id"]] = data

            ref.set.side_effect = set_doc
            snap = MagicMock()
            snap.exists = doc_id in store
            snap.to_dict.return_value = store.get(doc_id)
            snap.reference = ref
            ref.get.return_value = snap
            ref.delete.side_effect = lambda: store.pop(doc_id, None)
            return ref

        coll.document.side_effect = document
        coll.where.return_value.stream.side_effect = lambda: [
            MagicMock(to_dict=lambda data=data: data) for data in store.values()
        ]
        return coll

    client.collection.side_effect = collection

    with (
        patch.object(webhooks, "get_firestore_client", return_value=client),
        patch.object(webhooks, "validate_webhook_url", side_effect=lambda url: url),
    ):
        created = asyncio.run(webhooks.create_webhook("owner-1", "https://hooks.example.com/amvo"))
        listed = asyncio.run(webhooks.list_webhooks("owner-1"))

    assert created["url"] == "https://hooks.example.com/amvo"
    assert created["secret"]
    assert created["signature_header"] == "X-AMVO-Signature"
    assert listed[0]["webhook_id"] == created["webhook_id"]
    assert "secret" not in listed[0]


def test_webhook_delivery_failure_does_not_raise():
    client = MagicMock()
    client.collection.return_value.where.return_value.stream.return_value = [
        MagicMock(to_dict=lambda: {"webhook_id": "hook-1", "url": "https://hooks.example.com/amvo", "secret": "s3cret"})
    ]
    with (
        patch.object(webhooks, "get_firestore_client", return_value=client),
        patch.object(webhooks, "validate_webhook_url", side_effect=lambda url: url),
        patch.object(webhooks, "_post_webhook", side_effect=RuntimeError("downstream")),
    ):
        asyncio.run(webhooks.deliver_job_webhooks("owner-1", "job-1", "completed"))

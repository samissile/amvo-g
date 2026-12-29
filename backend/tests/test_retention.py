from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from app.core import retention


class FakeSnapshot:
    def __init__(self, doc_id, data, store, collection):
        self.id = doc_id
        self._data = data
        self.exists = data is not None
        self.reference = FakeReference(store, collection, doc_id)

    def to_dict(self):
        return dict(self._data) if self._data is not None else None


class FakeReference:
    def __init__(self, store, collection, doc_id):
        self._store = store
        self._collection = collection
        self._doc_id = doc_id

    def get(self):
        return FakeSnapshot(self._doc_id, self._store.get(self._collection, {}).get(self._doc_id), self._store, self._collection)

    def delete(self):
        self._store.get(self._collection, {}).pop(self._doc_id, None)


class FakeQuery:
    def __init__(self, store, collection, filters=None):
        self._store = store
        self._collection = collection
        self._filters = filters or []

    def where(self, field, op, value):
        return FakeQuery(self._store, self._collection, self._filters + [(field, op, value)])

    def stream(self):
        for doc_id, data in list(self._store.get(self._collection, {}).items()):
            if all(self._matches(data, field, op, value) for field, op, value in self._filters):
                yield FakeSnapshot(doc_id, data, self._store, self._collection)

    def _matches(self, data, field, op, value):
        current = data.get(field)
        if op == "<":
            return current is not None and current < value
        if op == "==":
            return current == value
        raise AssertionError(f"unsupported operator {op}")


class FakeFirestore:
    def __init__(self, store):
        self._store = store

    def collection(self, name):
        self._store.setdefault(name, {})
        return FakeCollection(self._store, name)


class FakeCollection(FakeQuery):
    def document(self, doc_id):
        return FakeReference(self._store, self._collection, doc_id)


class FakeBlob:
    def __init__(self, bucket, name):
        self._bucket = bucket
        self.name = name

    def delete(self):
        self._bucket.objects.discard(self.name)


class FakeBucket:
    def __init__(self, objects):
        self.objects = set(objects)

    def blob(self, name):
        return FakeBlob(self, name)

    def list_blobs(self, prefix=""):
        return [FakeBlob(self, name) for name in list(self.objects) if name.startswith(prefix)]


def test_retention_deletes_expired_job_and_unconfirmed_upload():
    now = datetime.now(timezone.utc)
    expired = now - timedelta(days=8)
    recent = now - timedelta(days=1)
    store = {
        "jobs": {
            "old-job": {
                "job_id": "old-job",
                "owner_uid": "user-1",
                "media_id": "old-media",
                "created_at": expired,
            },
            "kept-job": {
                "job_id": "kept-job",
                "owner_uid": "user-1",
                "media_id": "kept-media",
                "created_at": recent,
            },
        },
        "media_assets": {
            "old-media": {
                "media_id": "old-media",
                "owner_uid": "user-1",
                "object_name": "users/user-1/uploads/old-media/old.mp3",
                "created_at": expired,
            },
            "kept-media": {
                "media_id": "kept-media",
                "owner_uid": "user-1",
                "object_name": "users/user-1/uploads/kept-media/kept.mp3",
                "created_at": recent,
            },
        },
        "upload_sessions": {
            "abandoned": {
                "session_id": "abandoned",
                "owner_uid": "user-1",
                "object_name": "users/user-1/uploads/abandoned/clip.mp3",
                "status": "issued",
                "created_at": now - timedelta(hours=2),
                "expires_at": now - timedelta(minutes=5),
            }
        },
    }
    bucket = FakeBucket(
        {
            "users/user-1/jobs/old-job/transcript/transcript.txt",
            "users/user-1/uploads/old-media/old.mp3",
            "users/user-1/uploads/kept-media/kept.mp3",
            "users/user-1/uploads/abandoned/clip.mp3",
        }
    )

    with (
        patch.object(retention, "get_firestore_client", return_value=FakeFirestore(store)),
        patch.object(retention, "_bucket", return_value=bucket),
    ):
        result = retention.run_retention_pass()

    assert result["deleted_jobs"] == 1
    assert result["deleted_upload_sessions"] == 1
    assert "old-job" not in store["jobs"]
    assert "kept-job" in store["jobs"]
    assert "abandoned" not in store["upload_sessions"]
    assert "old-media" not in store["media_assets"]
    assert "kept-media" in store["media_assets"]
    assert "users/user-1/uploads/abandoned/clip.mp3" not in bucket.objects
    assert "users/user-1/uploads/old-media/old.mp3" not in bucket.objects
    assert "users/user-1/jobs/old-job/transcript/transcript.txt" not in bucket.objects
    assert "users/user-1/uploads/kept-media/kept.mp3" in bucket.objects


def test_retention_keeps_media_needed_by_remaining_job():
    now = datetime.now(timezone.utc)
    store = {
        "jobs": {
            "old-job": {
                "job_id": "old-job",
                "owner_uid": "user-1",
                "media_id": "shared-media",
                "created_at": now - timedelta(days=8),
            },
            "new-job": {
                "job_id": "new-job",
                "owner_uid": "user-1",
                "media_id": "shared-media",
                "created_at": now - timedelta(days=1),
            },
        },
        "media_assets": {
            "shared-media": {
                "media_id": "shared-media",
                "object_name": "users/user-1/uploads/shared-media/clip.mp3",
                "created_at": now - timedelta(days=8),
            }
        },
        "upload_sessions": {},
    }
    bucket = FakeBucket({"users/user-1/uploads/shared-media/clip.mp3", "users/user-1/jobs/old-job/transcript/transcript.txt"})

    with (
        patch.object(retention, "get_firestore_client", return_value=FakeFirestore(store)),
        patch.object(retention, "_bucket", return_value=bucket),
    ):
        retention.run_retention_pass()

    assert "old-job" not in store["jobs"]
    assert "new-job" in store["jobs"]
    assert "shared-media" in store["media_assets"]
    assert "users/user-1/uploads/shared-media/clip.mp3" in bucket.objects

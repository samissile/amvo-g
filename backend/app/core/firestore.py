"""Firestore client initialization."""

from functools import lru_cache

from google.cloud import firestore

from app.core.config import get_settings


@lru_cache(maxsize=1)
def get_firestore_client() -> firestore.Client:
    settings = get_settings()
    return firestore.Client(
        project=settings.firebase_project_id,
        database=settings.firestore_database_id or "(default)",
    )

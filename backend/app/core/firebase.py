"""Lazy Firebase Admin SDK initialization."""

from functools import lru_cache

import firebase_admin
from firebase_admin import credentials

from app.core.config import get_settings


@lru_cache(maxsize=1)
def get_firebase_app():
    settings = get_settings()
    options = {"projectId": settings.firebase_project_id} if settings.firebase_project_id else None
    try:
        return firebase_admin.get_app()
    except ValueError:
        # Cloud Run uses Application Default Credentials. Local development can
        # use GOOGLE_APPLICATION_CREDENTIALS or `gcloud auth application-default login`.
        return firebase_admin.initialize_app(credentials.ApplicationDefault(), options)

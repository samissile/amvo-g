"""Verify Google OIDC tokens issued to Cloud Tasks."""

from fastapi import Header
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token

from app.core.config import get_settings
from app.core.errors import AppError


async def verify_cloud_tasks_request(authorization: str | None = Header(default=None)) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise AppError("WORKER_AUTH_REQUIRED", "A Cloud Tasks OIDC token is required.", 401)

    audience = get_settings().worker_service_url
    service_account = get_settings().worker_service_account_email
    if not audience or not service_account:
        raise AppError("QUEUE_NOT_CONFIGURED", "Cloud Tasks worker authentication is not configured.", 503)

    token = authorization[7:].strip()
    try:
        claims = id_token.verify_oauth2_token(token, google_requests.Request(), audience=audience)
    except Exception as exc:
        raise AppError("WORKER_TOKEN_INVALID", "The Cloud Tasks OIDC token is invalid.", 401) from exc

    if claims.get("email") != service_account:
        raise AppError("WORKER_PRINCIPAL_INVALID", "The Cloud Tasks principal is not authorized.", 403)
    return claims.get("email", service_account)

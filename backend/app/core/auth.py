"""Firebase Authentication dependencies."""

from dataclasses import dataclass

from fastapi import Depends, Header
from firebase_admin import auth

from app.core.errors import AppError
from app.core.firebase import get_firebase_app


@dataclass(frozen=True)
class CurrentUser:
    uid: str
    email: str | None
    claims: dict


async def get_current_user(authorization: str | None = Header(default=None)) -> CurrentUser:
    if not authorization or not authorization.startswith("Bearer "):
        raise AppError(
            code="AUTH_REQUIRED",
            message="A Firebase ID token is required.",
            status_code=401,
        )

    token = authorization[7:].strip()
    if not token:
        raise AppError(
            code="AUTH_REQUIRED",
            message="A Firebase ID token is required.",
            status_code=401,
        )

    try:
        decoded = auth.verify_id_token(token, app=get_firebase_app(), check_revoked=True)
    except auth.ExpiredIdTokenError as exc:
        raise AppError("AUTH_TOKEN_EXPIRED", "The Firebase ID token has expired.", 401) from exc
    except auth.RevokedIdTokenError as exc:
        raise AppError("AUTH_TOKEN_REVOKED", "The Firebase ID token has been revoked.", 401) from exc
    except (auth.InvalidIdTokenError, ValueError) as exc:
        raise AppError("AUTH_TOKEN_INVALID", "The Firebase ID token is invalid.", 401) from exc

    uid = decoded.get("uid")
    if not uid:
        raise AppError("AUTH_TOKEN_INVALID", "The Firebase ID token has no user ID.", 401)

    return CurrentUser(uid=uid, email=decoded.get("email"), claims=decoded)


CurrentUserDependency = Depends(get_current_user)

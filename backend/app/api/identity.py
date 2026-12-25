"""Authenticated identity endpoints."""

from fastapi import APIRouter, Depends

from app.core.auth import CurrentUser, get_current_user

router = APIRouter(prefix="/me", tags=["identity"])


@router.get("")
async def get_me(user: CurrentUser = Depends(get_current_user)) -> dict:
    return {
        "uid": user.uid,
        "email": user.email,
        "claims": {
            key: value
            for key, value in user.claims.items()
            if key in {"email_verified", "admin", "organization_id"}
        },
    }

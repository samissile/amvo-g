"""Internal retention callback for Cloud Scheduler or Cloud Tasks OIDC."""

from fastapi import APIRouter, Depends

from app.core.retention import run_retention_pass
from app.core.worker_auth import verify_cloud_tasks_request
import asyncio

router = APIRouter(prefix="/internal", tags=["internal"])


@router.post("/retention")
async def run_internal_retention(_: str = Depends(verify_cloud_tasks_request)) -> dict:
    return await asyncio.to_thread(run_retention_pass)

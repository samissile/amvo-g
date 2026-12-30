"""Versioned API router."""

from fastapi import APIRouter

from app.api.agent import router as agent_router
from app.api.agent_keys import router as agent_keys_router
from app.api.health import router as health_router
from app.api.identity import router as identity_router
from app.api.jobs import agent_router as agent_jobs_router
from app.api.jobs import internal_router as internal_jobs_router
from app.api.jobs import router as jobs_router
from app.api.media import agent_router as agent_media_router
from app.api.media import router as media_router
from app.api.retention import router as retention_router
from app.api.settings import agent_router as agent_settings_router
from app.api.settings import router as settings_router
from app.api.webhooks import router as agent_webhooks_router

router = APIRouter()
router.include_router(health_router)
router.include_router(settings_router)
router.include_router(agent_settings_router)
router.include_router(identity_router)
router.include_router(agent_keys_router)
router.include_router(agent_router)
router.include_router(media_router)
router.include_router(agent_media_router)
router.include_router(jobs_router)
router.include_router(agent_jobs_router)
router.include_router(internal_jobs_router)
router.include_router(retention_router)
router.include_router(agent_webhooks_router)

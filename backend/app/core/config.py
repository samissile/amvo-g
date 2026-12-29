"""Application configuration loaded from environment variables."""

from functools import lru_cache
import os
from dataclasses import dataclass


DEFAULT_SEGMENT_TRANSCRIPTION_TIMEOUT_SECONDS = 20


@dataclass(frozen=True)
class Settings:
    app_name: str
    environment: str
    log_level: str
    api_prefix: str
    allowed_origins: tuple[str, ...]
    firebase_project_id: str | None
    firestore_database_id: str | None
    storage_bucket: str | None
    signing_service_account_email: str
    google_cloud_region: str
    agent_api_key_pepper: str | None
    tasks_location: str | None
    tasks_queue: str | None
    worker_service_url: str | None
    worker_service_account_email: str | None
    gemini_api_key: str | None
    gemini_transcription_model: str
    transcription_api_endpoint: str | None
    transcription_api_key: str | None
    transcription_model: str
    transcription_segment_seconds: int
    transcription_segment_timeout_seconds: float
    transcription_max_retries: int
    analysis_api_endpoint: str | None
    analysis_api_key: str | None
    analysis_model: str

    @classmethod
    def from_environment(cls) -> "Settings":
        origins = tuple(
            origin.strip()
            for origin in os.getenv("ALLOWED_ORIGINS", "http://localhost:5173").split(",")
            if origin.strip()
        )
        return cls(
            app_name=os.getenv("APP_NAME", "AMVO AI"),
            environment=os.getenv("ENVIRONMENT", "development"),
            log_level=os.getenv("LOG_LEVEL", "INFO"),
            api_prefix=os.getenv("API_PREFIX", "/api/v1"),
            allowed_origins=origins,
            firebase_project_id=os.getenv("FIREBASE_PROJECT_ID"),
            firestore_database_id=os.getenv("FIRESTORE_DATABASE_ID"),
            storage_bucket=os.getenv("STORAGE_BUCKET"),
            signing_service_account_email=os.getenv(
                "SIGNING_SERVICE_ACCOUNT_EMAIL",
                "amvo-runner@fluid-acrobat-472604-j1.iam.gserviceaccount.com",
            ),
            google_cloud_region=os.getenv("GOOGLE_CLOUD_REGION", "asia-east1"),
            agent_api_key_pepper=os.getenv("AGENT_API_KEY_PEPPER"),
            tasks_location=os.getenv("TASKS_LOCATION", os.getenv("GOOGLE_CLOUD_REGION", "asia-east1")),
            tasks_queue=os.getenv("TASKS_QUEUE"),
            worker_service_url=os.getenv("WORKER_SERVICE_URL"),
            worker_service_account_email=os.getenv("WORKER_SERVICE_ACCOUNT_EMAIL"),
            gemini_api_key=os.getenv("GEMINI_API_KEY"),
            gemini_transcription_model=os.getenv("GEMINI_TRANSCRIPTION_MODEL", "gemini-2.5-flash"),
            transcription_api_endpoint=os.getenv("TRANSCRIPTION_API_ENDPOINT"),
            transcription_api_key=os.getenv("TRANSCRIPTION_API_KEY"),
            transcription_model=os.getenv("TRANSCRIPTION_MODEL", "gemini-2.5-flash"),
            transcription_segment_seconds=int(os.getenv("TRANSCRIPTION_SEGMENT_SECONDS", "300")),
            transcription_segment_timeout_seconds=float(os.getenv("TRANSCRIPTION_SEGMENT_TIMEOUT_SECONDS", str(DEFAULT_SEGMENT_TRANSCRIPTION_TIMEOUT_SECONDS))),
            transcription_max_retries=int(os.getenv("TRANSCRIPTION_MAX_RETRIES", "3")),
            analysis_api_endpoint=os.getenv("ANALYSIS_API_ENDPOINT"),
            analysis_api_key=os.getenv("ANALYSIS_API_KEY"),
            analysis_model=os.getenv("ANALYSIS_MODEL", ""),
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings.from_environment()

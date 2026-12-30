# Replacement backend

This directory contains the new application and will replace the legacy `app/` service.

## Local run

```bash
cd backend
python -m pip install -r requirements.txt
hypercorn app.main:app --bind 127.0.0.1:8080 --reload
```

Endpoints:

- `GET /`
- `GET /api/v1/health/live`
- `GET /api/v1/health/ready`
- `GET /api/v1/me` (Firebase ID token)
- `POST|GET|DELETE /api/v1/agent-keys` (Firebase ID token)
- `GET /api/v1/agent/me` (`X-Agent-Key`)
- `GET /api/v1/agent/jobs` (`X-Agent-Key`, `jobs:read`)
- `GET /api/v1/agent/settings` (`X-Agent-Key`, `settings:read`)
- `PUT /api/v1/agent/settings` (`X-Agent-Key`, `settings:write`)
- `POST|GET|DELETE /api/v1/agent/webhooks` (`X-Agent-Key`, `webhooks:write`)
- `POST /api/v1/media/uploads` (Firebase ID token)
- `POST /api/v1/media/uploads/{session_id}/confirm` (Firebase ID token)
- `GET /api/v1/media/{media_id}/download` (Firebase ID token)
- `POST /api/v1/agent/media/uploads` (`X-Agent-Key`, `media:write`)
- `POST /api/v1/agent/media/uploads/{session_id}/confirm` (`X-Agent-Key`, `media:write`)
- `GET /api/v1/agent/media/{media_id}/download` (`X-Agent-Key`, `media:read`)
- `POST /api/v1/jobs` (Firebase ID token, `Idempotency-Key` recommended)
- `GET /api/v1/jobs/{job_id}/artifacts/{artifact}` (Firebase ID token)
- `POST /api/v1/jobs/{job_id}/cancel` (Firebase ID token)
- `POST /api/v1/agent/jobs` (`X-Agent-Key`, `jobs:write`)
- `GET /api/v1/agent/jobs/{job_id}/artifacts/{artifact}` (`X-Agent-Key`, `exports:read`)
- `POST /api/v1/agent/jobs/{job_id}/cancel` (`X-Agent-Key`, `jobs:write`)
- `POST /api/v1/internal/jobs/{job_id}/execute` (Cloud Tasks OIDC only)
- `POST /api/v1/internal/retention` (Cloud Scheduler or Cloud Tasks OIDC only)
- `GET /docs`

## Local regression tests

From `backend/` in the same Python environment used for the local run, install `pytest` with `python -m pip install pytest`, then run `python -m pytest -q`. The tests mock Firestore, Cloud Tasks dispatch, media processing, and signed URL generation; no cloud credentials are needed.

## Upload flow

1. Request an upload session with `filename`, `content_type`, and `size_bytes`.
2. Upload the bytes directly to the returned Cloud Storage `upload_url` with every header returned in `headers`, including `Content-Type` and `x-goog-content-length-range`. The signed range is 1 byte through the declared `size_bytes` (still capped at 2 GiB).
3. Call the session confirmation endpoint.
4. Use the returned media ID to create a processing job with an `Idempotency-Key`.
5. Poll the job endpoint, or register an agent webhook for terminal status callbacks.

Supported artifact names are `transcript`, `transcript-json`, `analysis`, and `analysis-markdown`. Each response contains a short-lived signed URL after the caller's job ownership is verified.

## Frontend

The replacement React/Vite shell lives in `frontend/`. It uses Firebase Email/Password authentication with persistent browser-local sessions; enable that provider in Firebase Authentication and add the frontend domains to Authorized domains. Disable new account creation in Firebase Console so the public API key cannot register users. The UI supports sign-in/out, password reset, direct signed uploads with progress, job polling/cancellation/retry, and transcript/analysis artifact views and downloads.

## Deployment checklist

- Build the frontend with its `VITE_*` values configured and deploy `frontend/dist` to Firebase Hosting or another static host. Configure the API origin and ensure backend CORS allows the exact frontend origin.
- Enable Firebase Email/Password sign-in; configure authorized domains and appropriate account/password policies. Disable new user signup / account creation for Email/Password in Firebase Console. The Firebase web config is public client configuration, not a secret.
- Keep the Cloud Storage bucket private. Configure bucket CORS for the deployed frontend origin and the signed upload/download methods and headers used by the app, including `Content-Type` and `x-goog-content-length-range`. Set `SIGNING_SERVICE_ACCOUNT_EMAIL` to the signed-URL signer when deploying to another project; if unset, it uses `amvo-runner@fluid-acrobat-472604-j1.iam.gserviceaccount.com`. The runtime identity needs `iam.serviceAccounts.signBlob` on that signer.
- Deploy the backend container to Cloud Run with a dedicated service account. Grant only required Firestore, Storage, Cloud Tasks, and URL-signing permissions. Set worker URL, audience, and service-account values consistently. `cloudbuild.yaml` deploys Cloud Run service `amvo` with a 15-minute (`900s`) request timeout so a worker can finish more than one 300-second transcription segment before Cloud Run returns 504.
- Create the Cloud Tasks queue and configure retry/rate limits. Verify OIDC audience and worker service-account identity. Each dispatched task sets `dispatch_deadline` to 930 seconds so Cloud Tasks does not cancel a 15-minute worker request at the default 10-minute HTTP deadline. Queue retry backoff, max attempts, and any queue-level deadline override remain queue settings outside this repository.
- Schedule retention with Cloud Scheduler (or an equivalent caller) instead of relying on the Cloud Run process staying alive. Create an HTTP job that `POST`s `https://<cloud-run-url>/api/v1/internal/retention` at least daily, with an OIDC token whose audience is `WORKER_SERVICE_URL` and whose service account is `WORKER_SERVICE_ACCOUNT_EMAIL` — the same identity Cloud Tasks uses for `/internal/jobs/{job_id}/execute`. The API also runs a best-effort retention pass on startup. The pass deletes jobs older than seven days, abandoned upload sessions and their Storage objects, and media that no remaining job still needs. Expired-job cleanup queries `jobs.created_at < cutoff`; abandoned sessions query `upload_sessions.expires_at` and `created_at`. Those are single-field range queries and use Firestore’s automatic indexes. If a query fails, the pass falls back to streaming the collection.
- Store `AGENT_API_KEY_PEPPER`, transcription provider credentials, and analysis provider credentials in Secret Manager; inject them as Cloud Run secrets. Never put these in frontend variables.
- Configure `FIREBASE_PROJECT_ID`, `STORAGE_BUCKET`, `ALLOWED_ORIGINS`, Cloud Tasks settings, and provider endpoints/models for the selected project. Set `FIRESTORE_DATABASE_ID` to a Native mode Firestore database when the project's default database cannot be used; leave it unset or empty to keep using `(default)`.
- Run end-to-end tests for sign-in, password reset, upload confirmation, job execution, cancellation, artifact ownership, signed URL expiry, retention, and CORS before launch. Confirm the sign-in screen has no create-account control.

For `transcription_analysis` jobs, configure `ANALYSIS_API_ENDPOINT`, `ANALYSIS_API_KEY`, and `ANALYSIS_MODEL` for an OpenAI-compatible text chat-completions endpoint supporting JSON-object response mode. The worker requests schema-validated JSON and writes private `analysis.json` and `analysis.md` artifacts. Transcript text is treated as untrusted source material. Store the analysis key in Secret Manager. Successful analysis jobs end as `completed`.

## Transcription provider

The worker uses the official Gemini Generative Language API as its primary transcription provider. Set `GEMINI_API_KEY` (Secret Manager) and optionally `GEMINI_TRANSCRIPTION_MODEL` (defaults to `gemini-2.5-flash`). If Gemini fails, it falls back to the existing OpenAI-compatible chat-completions provider; configure `TRANSCRIPTION_API_ENDPOINT`, `TRANSCRIPTION_API_KEY`, and `TRANSCRIPTION_MODEL` to enable this fallback. Audio is split into bounded segments before submission. Transcript text and JSON are saved as private Cloud Storage objects, not embedded in Firestore.


Job metadata is stored in Firestore before Cloud Tasks dispatch. The same idempotency key and owner return the existing job instead of creating a duplicate. Cloud Tasks sends an OIDC-authenticated request to the internal callback. The worker downloads the source, validates it with FFprobe, applies FFmpeg `loudnorm` volume normalization (`loudnorm=I=-16:TP=-1.5:LRA=11`) and encodes 16 kHz, 64 kbps, mono MP3, segments the audio with stream copy so those parameters are preserved, calls Gemini with the configured fallback endpoint when needed, and saves transcript artifacts in private Storage. Each segment has a transcription time budget of `TRANSCRIPTION_SEGMENT_TIMEOUT_SECONDS` (default 20). The remaining budget is passed as the provider HTTP timeout. If a segment exceeds that budget, the worker retries that segment once with a fresh 20-second budget. If the retry also exceeds the budget, the worker records a `segment_timeout` quality warning, persists the skipped segment, and continues with the next segment. Jobs with one or more skipped segments finish as `partially_completed`. If every segment is skipped, analysis is omitted and the job still finishes as `partially_completed` with an empty or placeholder transcript.

The worker uses temporary directories that are removed after processing. Finished transcription segments are stored as private Cloud Storage objects so a Cloud Tasks retry can resume from the next unfinished segment when normalized audio is already available. An in-progress attempt holds a short Firestore lease that is refreshed while the worker is running; a later retry does not reclaim the job until that lease expires. The Cloud Run service account needs Firestore, Cloud Storage, Cloud Tasks, and URL-signing permissions. Store `AGENT_API_KEY_PEPPER`, `GEMINI_API_KEY`, and any fallback `TRANSCRIPTION_API_KEY` in Secret Manager.

# AMVO AI Public API for AI Agents

**API version:** `v1`  
**Base path:** `/api/v1`  
**Purpose:** secure media upload, transcription, and optional AI analysis.

This document describes the implemented replacement API in `backend/app`. It is intended for AI agents and automation clients. The interactive OpenAPI document is also available at `https://api.amvo.pp.ua/docs` on the deployed API. The production API origin is `https://api.amvo.pp.ua`.

## Browser app API coverage

The React web app uses Firebase Email/Password authentication and sends the Firebase ID token as `Authorization: Bearer <token>`. It uploads media directly to signed Cloud Storage URLs, then confirms the upload and creates an asynchronous analysis job. The API origin is configured by `VITE_API_BASE_URL` (defaults locally to `http://localhost:8080/api/v1`).

In addition to the upload/job endpoints below, the app calls:

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/v1/jobs` | List the current user's most recent 100 jobs; response is `{ "jobs": [...] }`. |
| `GET` | `/api/v1/settings` | Get saved transcription and summary prompts plus built-in defaults. |
| `PUT` | `/api/v1/settings` | Save prompts for future jobs; body fields are `transcription_prompt` (max 4000 chars) and `summary_prompt` (max 8000 chars); response includes `ok: true` and the saved fields. |

The web app creates jobs with `job_type: "transcription_analysis"`, polls job status approximately every three seconds, and uses `POST /jobs/{job_id}/cancel` or `GET /jobs/{job_id}/artifacts/{artifact}` for cancellation and downloads. The UI file picker is limited to the same content types the upload API accepts. Agent clients can list jobs with `GET /api/v1/agent/jobs`, register webhooks, and read or update the key owner's saved prompts with `GET`/`PUT /api/v1/agent/settings`. Job create still does not accept per-job prompts; saved prompts apply to new jobs for that owner.

## Agent quickstart

An agent uses a scoped key created by the human owner of an AMVO AI account. The key is shown only once. Send it as `X-Agent-Key` on agent endpoints.

```bash
# 1. Create an upload session
curl -X POST "$AMVO_API/api/v1/agent/media/uploads" \
  -H "X-Agent-Key: $AMVO_AGENT_KEY" \
  -H "Content-Type: application/json" \
  -d '{"filename":"meeting.mp3","content_type":"audio/mpeg","size_bytes":1234567}'

# 2. Upload the bytes to the returned upload_url. Send every returned header.
curl -X PUT "$UPLOAD_URL" \
  -H "Content-Type: audio/mpeg" \
  -H "x-goog-content-length-range: 1,1234567" \
  --data-binary @meeting.mp3

# 3. Confirm the upload and retain media_id
curl -X POST "$AMVO_API/api/v1/agent/media/uploads/$SESSION_ID/confirm" \
  -H "X-Agent-Key: $AMVO_AGENT_KEY"

# 4. Queue a job. Use a stable idempotency key when retrying this request.
curl -X POST "$AMVO_API/api/v1/agent/jobs" \
  -H "X-Agent-Key: $AMVO_AGENT_KEY" \
  -H "Idempotency-Key: meeting-2025-01-01" \
  -H "Content-Type: application/json" \
  -d '{"media_id":"MEDIA_ID","job_type":"transcription_analysis","language":"en"}'

# 5. Poll until status is terminal, or wait for a webhook
curl "$AMVO_API/api/v1/agent/jobs/$JOB_ID" -H "X-Agent-Key: $AMVO_AGENT_KEY"
curl "$AMVO_API/api/v1/agent/jobs" -H "X-Agent-Key: $AMVO_AGENT_KEY"

# 6. Request an artifact URL after completion
curl "$AMVO_API/api/v1/agent/jobs/$JOB_ID/artifacts/transcript" \
  -H "X-Agent-Key: $AMVO_AGENT_KEY"
```

`$AMVO_API` is the API origin; for production, set it to `https://api.amvo.pp.ua`. Do not append `/api/v1` to it in the commands above.

## Authentication

### Agent authentication

Use:

```http
X-Agent-Key: amvo_agent_<secret>
```

Agent keys are scoped to the account that created them. A revoked or expired key returns `401`. A missing scope returns `403`.

### Human/browser authentication

Endpoints without the `/agent` path use a Firebase ID token:

```http
Authorization: Bearer <firebase-id-token>
```

Agents normally do not need Firebase authentication: a human creates and manages the agent key through the web app or the `/agent-keys` endpoints.

## Common response and error formats

Successful responses are JSON unless stated otherwise. Errors use this shape:

```json
{
  "error": {
    "code": "MEDIA_NOT_FOUND",
    "message": "The media asset was not found.",
    "request_id": "request-id-or-null",
    "retryable": false,
    "details": {}
  }
}
```

Use `request_id` when contacting the service owner. Retry only when `retryable` is `true`, or for transient transport failures. Important status codes include:

| Status | Meaning |
|---|---|
| `400` | Invalid request or state |
| `401` | Missing or invalid Firebase token or agent key |
| `403` | Agent key lacks the required scope |
| `404` | Resource is not owned by the caller or does not exist |
| `409` | Resource exists but is not ready, such as an artifact |
| `410` | Upload session expired |
| `413` | Media exceeds a size or duration limit |
| `415` | Unsupported media content type |
| `422` | Media cannot be processed |
| `503` | A required service or queue is unavailable |

## Upload API

### `POST /api/v1/agent/media/uploads`

**Auth:** `X-Agent-Key`; scope `media:write`  
Creates a 15-minute signed Cloud Storage upload URL.

Request:

```json
{
  "filename": "meeting.mp3",
  "content_type": "audio/mpeg",
  "size_bytes": 1234567
}
```

Constraints:

- `filename`: 1–255 characters. The `filename` returned in upload confirmation and job responses preserves the original display name, including Unicode, spaces, and ordinary punctuation, after removing directory components and control characters and trimming surrounding whitespace. The Cloud Storage object path (`object_name`) uses a separate sanitized name.
- `size_bytes`: greater than zero and no more than 2 GiB (`2147483648`).
- Supported content types: `audio/mpeg`, `audio/mp4`, `audio/wav`, `audio/x-wav`, `audio/aac`, `audio/flac`, `audio/ogg`, `audio/opus`, `audio/webm`, `video/mp4`, `video/webm`, `video/quicktime`, `video/x-matroska`.

Response `201`:

```json
{
  "session_id": "upload-session-id",
  "object_name": "users/OWNER/uploads/SESSION/meeting.mp3",
  "upload_url": "https://storage.googleapis.com/...",
  "method": "PUT",
  "headers": {"Content-Type": "audio/mpeg", "x-goog-content-length-range": "1,1234567"},
  "expires_at": "2025-01-01T00:15:00+00:00",
  "max_bytes": 2147483648
}
```

Upload directly to `upload_url` with `PUT`. The signed URL is independent of the API authentication header; send every header returned by the API, including the exact `Content-Type` and `x-goog-content-length-range` (`1,<size_bytes>`), and the file as the request body. Cloud Storage rejects a body outside that range. Confirm still checks that the stored size matches the declared size.

### `POST /api/v1/agent/media/uploads/{session_id}/confirm`

**Auth:** `X-Agent-Key`; scope `media:write`  
Validates that the object exists and its size and content type match the session. A successful response creates a ready media asset:

```json
{
  "media_id": "media-id",
  "owner_uid": "owner user ID",
  "object_name": "users/OWNER/uploads/SESSION/meeting.mp3",
  "filename": "meeting.mp3",
  "content_type": "audio/mpeg",
  "size_bytes": 1234567,
  "status": "ready",
  "created_at": "2025-01-01T00:00:00+00:00",
  "updated_at": "2025-01-01T00:00:00+00:00"
}
```

The current implementation includes `owner_uid` in this response; clients should treat it as informational and must not use it to select another owner. Confirming an already confirmed session is idempotent.

### `GET /api/v1/agent/media/{media_id}/download`

**Auth:** `X-Agent-Key`; scope `media:read`  
Returns a short-lived signed `GET` URL for the original media:

```json
{
  "media_id": "media-id",
  "download_url": "https://storage.googleapis.com/...",
  "expires_in_seconds": "900"
}
```

## Jobs API

### `POST /api/v1/agent/jobs`

**Auth:** `X-Agent-Key`; scope `jobs:write`  
Queues processing for a ready media asset. `Idempotency-Key` is strongly recommended and can be up to 200 characters. Repeating the same key for the same owner returns the original job instead of creating a duplicate.

Request:

```json
{
  "media_id": "media-id",
  "job_type": "transcription_analysis",
  "language": "en",
  "analysis_profile": "default"
}
```

Fields:

- `media_id` is required.
- `job_type` is `transcription` or `transcription_analysis`; default is `transcription_analysis`.
- `language` is optional and limited to 30 characters.
- `analysis_profile` is optional and limited to 100 characters.

Response `201` is a job object. It usually starts as `dispatched` after Cloud Tasks accepts it:

```json
{
  "job_id": "job-id",
  "media_id": "media-id",
  "job_type": "transcription_analysis",
  "language": "en",
  "analysis_profile": "default",
  "status": "dispatched",
  "step": "waiting_for_worker",
  "progress": 0,
  "retry_count": 0,
  "error_code": null,
  "error_message": null,
  "created_at": "2025-01-01T00:00:00+00:00",
  "updated_at": "2025-01-01T00:00:00+00:00",
  "started_at": null,
  "completed_at": null
}
```

### `GET /api/v1/agent/jobs`

**Auth:** `X-Agent-Key`; scope `jobs:read`  
Returns `{ "jobs": [...] }` with the caller’s most recent 100 jobs, newest first. Browser clients keep using `GET /api/v1/jobs` with a Firebase ID token.

### `GET /api/v1/agent/jobs/{job_id}`

**Auth:** `X-Agent-Key`; scope `jobs:read`  
Returns the current job object. Poll with backoff (for example, every 3–10 seconds) until the status is terminal.

Possible statuses currently used by the worker:

- Non-terminal: `queued`, `dispatched`, `processing`, `transcribing`, `analyzing`.
- Terminal: `completed`, `partially_completed`, `failed`, `cancelled`.

`step` gives a more specific human-readable machine value, such as `waiting_for_worker`, `preparing_media`, `transcribing`, `analyzing`, `completed`, `failed`, or `cancelled`. `progress` is an integer from 0 to 100. On failure, inspect `error_code` and `error_message`.

### `POST /api/v1/agent/jobs/{job_id}/cancel`

**Auth:** `X-Agent-Key`; scope `jobs:write`  
Requests cancellation. The response is the resulting job object. Cancellation is safe to repeat; an already terminal job is returned unchanged.

### `GET /api/v1/agent/jobs/{job_id}/artifacts/{artifact}`

**Auth:** `X-Agent-Key`; scope `exports:read`  
Returns a signed download URL for one of these exact artifact names:

- `transcript` — UTF-8 plain-text transcript.
- `transcript-json` — JSON object with `text`, `language`, and `segments`.
- `analysis` — JSON analysis result (available for `transcription_analysis`).
- `analysis-markdown` — Markdown analysis report (available for `transcription_analysis`).

Response:

```json
{
  "job_id": "job-id",
  "artifact": "transcript",
  "download_url": "https://storage.googleapis.com/...",
  "expires_in_seconds": "900"
}
```

Artifact URLs expire after 15 minutes. Request a fresh URL when needed. An artifact that is valid but not ready returns `409 ARTIFACT_NOT_READY`; an unknown artifact name returns `404 ARTIFACT_NOT_FOUND`.

## Settings API

Saved prompts belong to the key owner. Agents cannot read or write another user's settings. Blank prompts use the built-in defaults on new jobs. Job create does not accept per-job prompt fields.

### `GET /api/v1/agent/settings`

**Auth:** `X-Agent-Key`; scope `settings:read`  
Returns the owner's saved transcription and summary prompts plus the built-in defaults:

```json
{
  "transcription_prompt": "",
  "summary_prompt": "",
  "default_transcription_prompt": "Please provide a verbatim transcription of this audio file. ...",
  "default_summary_prompt": "請根據以下演講稿進行分析，並以繁體中文回答：..."
}
```

### `PUT /api/v1/agent/settings`

**Auth:** `X-Agent-Key`; scope `settings:write`  
Saves prompts for future jobs owned by the same account. Existing keys without `settings:write` cannot update prompts.

Request:

```json
{
  "transcription_prompt": "Transcribe verbatim, including speaker names when spoken.",
  "summary_prompt": "Summarize the meeting in English with action items."
}
```

`transcription_prompt` is limited to 4000 characters. `summary_prompt` is limited to 8000 characters. Response includes `ok: true` and the saved fields.

## Agent key management (Firebase-authenticated)

These endpoints manage credentials for the current Firebase user. They are useful for an account-management integration, but an agent cannot bootstrap its own key.

### `POST /api/v1/agent-keys`

**Auth:** Firebase ID token.

Request:

```json
{"name":"Reporting agent","scopes":["media:write","jobs:write","jobs:read","exports:read"],"expires_at":"2025-12-31T00:00:00Z"}
```

`name` is 1–80 characters. `expires_at` is optional and must be in the future. Allowed scopes are:

`media:read`, `media:write`, `jobs:read`, `jobs:write`, `exports:read`, `webhooks:write`, `settings:read`, `settings:write`.

Response `201`:

```json
{
  "key":"amvo_agent_<secret>",
  "warning":"Store this key now. It will not be shown again.",
  "credential": {
    "key_id":"key-id",
    "name":"Reporting agent",
    "scopes":["exports:read","jobs:read"],
    "created_at":"2025-01-01T00:00:00+00:00",
    "expires_at":null,
    "revoked_at":null,
    "last_used_at":null,
    "key_hint":"abc123"
  }
}
```

### `GET /api/v1/agent-keys`

**Auth:** Firebase ID token. Returns `{ "keys": [...] }`. The secret itself is never returned.

### `DELETE /api/v1/agent-keys/{key_id}`

**Auth:** Firebase ID token. Revokes the key and returns `204 No Content`.

## Identity and health

| Method | Path | Auth | Response |
|---|---|---|---|
| `GET` | `/api/v1/agent/me` | `X-Agent-Key` | key ID, name, owner UID, scopes |
| `GET` | `/api/v1/me` | Firebase ID token | current user UID, email, selected claims |
| `GET` | `/api/v1/health/live` | none | `{ "status": "ok" }` |
| `GET` | `/api/v1/health/ready` | none | `{ "status": "ready" }` |
| `GET` | `/` | none | service name, version, status |

## Browser-authenticated equivalents

For a browser or trusted integration using a Firebase ID token, the media and job operations are the same under the non-agent paths:

- `POST /api/v1/media/uploads`
- `POST /api/v1/media/uploads/{session_id}/confirm`
- `GET /api/v1/media/{media_id}/download`
- `GET /api/v1/jobs` (Firebase ID token; returns the most recent 100 jobs)
- `GET /api/v1/agent/jobs` (`X-Agent-Key`, `jobs:read`; same 100-job list)
- `GET /api/v1/settings` and `PUT /api/v1/settings` (Firebase ID token; per-user transcription and summary prompts)
- `GET /api/v1/agent/settings` (`X-Agent-Key`, `settings:read`; same prompt settings for the key owner)
- `PUT /api/v1/agent/settings` (`X-Agent-Key`, `settings:write`; same prompt settings for the key owner)
- `POST /api/v1/jobs`
- `GET /api/v1/jobs/{job_id}`
- `GET /api/v1/jobs/{job_id}/artifacts/{artifact}`
- `POST /api/v1/jobs/{job_id}/cancel`

The request and response schemas are identical; replace `X-Agent-Key` with `Authorization: Bearer <firebase-id-token>`.

The web app displays job history and keeps polling the active job every three seconds. Its prompt settings are stored per user and apply to new jobs; blank prompts use built-in defaults. The upload control offers the backend's supported content types. Signed upload URLs are used for the actual file transfer, so the Firebase token is sent only to the API, not to Cloud Storage.

1. Preserve `media_id` and `job_id`; do not infer them from filenames.
2. Use a deterministic `Idempotency-Key` for job creation retries.
3. Do not retry `400`, `401`, `403`, `404`, `409`, `410`, `413`, or `415` without changing the request or waiting for the documented state transition.
4. Treat signed URLs as secrets and use them before their 900-second expiry.
5. Poll jobs with exponential backoff and stop at the four terminal statuses.
6. Keep the agent key in a secret store. It cannot be recovered after creation; revoke and create a new key if it is exposed.
7. Polling remains supported. Agents with `webhooks:write` can also register an HTTPS callback for terminal job status.

## Webhooks

### `POST /api/v1/agent/webhooks`

**Auth:** `X-Agent-Key`; scope `webhooks:write`  
Registers a callback URL for the key owner.

```json
{"url":"https://hooks.example.com/amvo"}
```

The URL must be HTTPS. Localhost, link-local, private, and other non-public targets are rejected. Response `201` includes `webhook_id`, `url`, `created_at`, a one-time `secret`, and `signature_header` (`X-AMVO-Signature`). Store the secret; list does not return it again.

### `GET /api/v1/agent/webhooks`

**Auth:** `X-Agent-Key`; scope `webhooks:write`  
Returns `{ "webhooks": [{ "webhook_id", "url", "created_at" }] }`.

### `DELETE /api/v1/agent/webhooks/{webhook_id}`

**Auth:** `X-Agent-Key`; scope `webhooks:write`  
Deletes the webhook and returns `204 No Content`.

When a job reaches `completed`, `partially_completed`, `failed`, or `cancelled`, AMVO POSTs JSON to each registered URL:

```json
{"job_id":"job-id","status":"completed","timestamp":"2025-01-01T00:00:00+00:00"}
```

The raw body is signed with HMAC-SHA256 using the webhook secret. Verify `X-AMVO-Signature: sha256=<hex digest>`. Delivery failures are logged and do not change job status.

## Operational limits and implementation notes

- Upload sessions expire after 15 minutes.
- Uploads are limited to 2 GiB by the API. Processing rejects media longer than 24 hours.
- Processing runs asynchronously through Cloud Tasks and private Cloud Storage.
- Transcripts and analyses are returned through signed URLs; they are not embedded in the job response.
- The readiness endpoint currently reports a static ready response; it does not verify every external dependency.
- The internal `POST /api/v1/internal/jobs/{job_id}/execute` callback is for Cloud Tasks OIDC requests only. Agents must not call it.
- The internal `POST /api/v1/internal/retention` callback uses the same OIDC check and is intended for Cloud Scheduler. Agents must not call it.
- Jobs and related files are kept for seven days.

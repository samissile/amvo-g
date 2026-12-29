# AMVO AI frontend

React/Vite frontend for secure media upload and job results.

## Local setup

1. Copy `env.sample` to `.env.local` and enter Firebase Web App settings plus `VITE_API_BASE_URL`.
2. In Firebase Console, enable **Email/Password** under Authentication → Sign-in method and add local/deployed domains to Authorized domains. New self-service signup is closed in this app. Disable account creation for the Email/Password provider in Firebase Console (Authentication → Settings → User actions, or the equivalent “Enable create (sign-up)” control) so the public web API key cannot be used to register new users.
3. Install and run:

```bash
npm ci
npm run dev
```

The app supports sign-in/out, password reset, persistent browser-local Firebase Auth, direct signed uploads with progress, job polling/cancellation, retrying failed analysis against uploaded media, and transcript/analysis views with artifact downloads. It does not offer a create-account path. Signed artifact URLs are short-lived; the app requests fresh links for completed jobs.

## Deploy

`firebase.json` configures Firebase Hosting for the Vite `dist/` output. A push to `main` runs the repository root `cloudbuild.yaml`, which still deploys the Cloud Run API and also builds this app with the production `VITE_*` values and deploys `frontend/dist` to Hosting site `fluid-acrobat-472604-j1`.

For a manual Hosting deploy, set the same production Vite environment variables, run `npm run build`, then deploy Hosting with the Firebase CLI after selecting the correct project. Vite embeds those values in public browser assets, so never put provider credentials or other secrets in frontend variables. The production API base URL is `https://amvo-192366523185.asia-east1.run.app/api/v1`.

Configure the API origin and ensure the backend allows the deployed origin. Configure Cloud Storage CORS for the deployed origin and signed `PUT`/`GET` requests. See `backend/README.md` for the backend Cloud Run deployment and IAM checklist. The Cloud Build runtime service account must be allowed to deploy Firebase Hosting.

# AMVO AI frontend

React/Vite frontend for secure media upload and job results.

## Local setup

1. Copy `env.sample` to `.env.local` and enter Firebase Web App settings plus `VITE_API_BASE_URL`.
2. In Firebase Console, enable **Email/Password** under Authentication → Sign-in method and add local/deployed domains to Authorized domains.
3. Install and run:

```bash
npm ci
npm run dev
```

The app supports account creation, sign-in/out, persistent browser-local Firebase Auth, direct signed uploads with progress, job polling/cancellation, retrying failed analysis against uploaded media, and transcript/analysis views with artifact downloads. Signed artifact URLs are short-lived; the app requests fresh links for completed jobs.

## Deploy

`firebase.json` configures Firebase Hosting for the Vite `dist/` output. Build with `npm run build`, then deploy Hosting with the Firebase CLI after selecting the correct project. Set Vite environment variables at build time; Vite embeds them in public browser assets, so never put provider credentials or other secrets in frontend variables.

Configure the API origin and ensure the backend allows the deployed origin. Configure Cloud Storage CORS for the deployed origin and signed `PUT`/`GET` requests. See `backend/README.md` for the backend Cloud Run deployment and IAM checklist.

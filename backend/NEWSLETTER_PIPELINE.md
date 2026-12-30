# Daily Newsletter Pipeline Setup & Operations

Automated daily pipeline integrated into `icognition-api` that fetches unread newsletters from Gmail, summarizes them with **Gemini 4 Neon** (configured via YAML), saves each bullet point as an iCognition **Document** tagged with its newsletter source(s) & category under the **Newsletter** Smart Folder, generates vector embeddings for chat RAG & search, and archives/labels processed Gmail threads.

---

## Configuration Files (No Code Changes Needed)
- **Gmail label (`Newsletters`), lookback window, optional display tags, timezone, chunking:** [agent/newsletter_config.yaml](agent/newsletter_config.yaml)
  - The pipeline searches Gmail for `label:Newsletters is:unread newer_than:2d` (so you simply create Gmail filter rules applying the **Newsletters** label—with or without "Skip the Inbox"—instead of hardcoding sender email addresses).
- **Summarization & merge prompts:** [agent/prompts/newsletter.yaml](agent/prompts/newsletter.yaml)
- **Gemini model & thinking level (`newsletter_model: neon`, `newsletter_thinking_level: high`):** [agent/agent_config.yaml](agent/agent_config.yaml)

---

## 1. Run Database Migration
```bash
cd backend && uv run alembic upgrade head
```
*(In Cloud Run deployments, `cloudbuild-backend.yaml` runs `alembic upgrade head` automatically before deploying.)*

---

## 2. One-Time Gmail OAuth Setup
1. Enable required APIs:
   ```bash
   gcloud services enable gmail.googleapis.com cloudscheduler.googleapis.com secretmanager.googleapis.com
   ```
2. In GCP Console → **APIs & Services → Credentials**, create an **OAuth 2.0 Client ID** (`Desktop app`) and add your Gmail address as a test user on the OAuth consent screen if the app is in Testing mode.
3. Generate your long-lived refresh token and verify your `Newsletters` label ID (`Label_16`):
   ```bash
   cd backend
   GMAIL_CLIENT_ID="..." GMAIL_CLIENT_SECRET="..." uv run python scripts/generate_gmail_refresh_token.py
   ```
4. Add credentials to `backend/.env` for local testing:
   ```env
   GMAIL_CLIENT_ID=...
   GMAIL_CLIENT_SECRET=...
   GMAIL_REFRESH_TOKEN=...
   GMAIL_NEWSLETTERS_LABEL_ID=Label_16
   REPORT_TIMEZONE=America/New_York
   NEWSLETTER_USER_ID=<your-firebase-uid>
   NEWSLETTER_JOB_SECRET=<random-local-secret>
   ```

---

## 3. Local Dry-Run & End-to-End Test
Preview without writing to Postgres or modifying Gmail:
```bash
curl -X POST "http://localhost:8000/jobs/daily-newsletter-report?dry_run=true" \
  -H "X-Newsletter-Job-Secret: $NEWSLETTER_JOB_SECRET"
```
Run for real (commits to Postgres, creates Documents + embeddings, then archives & labels Gmail):
```bash
curl -X POST "http://localhost:8000/jobs/daily-newsletter-report" \
  -H "X-Newsletter-Job-Secret: $NEWSLETTER_JOB_SECRET"
```

---

## 4. GCP Secret Manager & Cloud Scheduler Setup
1. Store the 3 Gmail secrets in Secret Manager (`stg-icognition`):
   ```bash
   printf '%s' "$GMAIL_CLIENT_ID"     | gcloud secrets create GMAIL_CLIENT_ID --data-file=-
   printf '%s' "$GMAIL_CLIENT_SECRET" | gcloud secrets create GMAIL_CLIENT_SECRET --data-file=-
   printf '%s' "$GMAIL_REFRESH_TOKEN" | gcloud secrets create GMAIL_REFRESH_TOKEN --data-file=-
   ```
   *(The owner user is automatically resolved by matching the authorized Gmail inbox email against `users.email`; only set `NEWSLETTER_USER_ID` if your Gmail address differs from your iCognition login.)*
2. Bind those 3 secrets in [cloudbuild-backend.yaml](cloudbuild-backend.yaml) `--set-secrets` and set `NEWSLETTER_OIDC_AUDIENCE` + `NEWSLETTER_SCHEDULER_SA_EMAIL`, then deploy Cloud Run.
3. Create the daily Cloud Scheduler job (`08:30 America/New_York`):
   ```bash
   gcloud scheduler jobs create http daily-newsletter-report \
     --location=us-central1 \
     --schedule="30 8 * * *" \
     --time-zone="America/New_York" \
     --uri="https://stg.api.icognition.ai/jobs/daily-newsletter-report" \
     --http-method=POST \
     --oidc-service-account-email="scheduler-invoker@stg-icognition.iam.gserviceaccount.com" \
     --oidc-token-audience="https://stg.api.icognition.ai/jobs/daily-newsletter-report"
   ```

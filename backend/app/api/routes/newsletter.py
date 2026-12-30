"""
API routes for the Daily Newsletter Pipeline.

Endpoints:
- ``GET  /healthz``                           — lightweight health check (Cloud Run / Scheduler)
- ``POST /jobs/daily-newsletter-report``      — daily pipeline trigger (Cloud Scheduler OIDC, job secret, or Firebase user)
- ``GET  /api/v1/newsletters/reports``        — list recent daily newsletter reports
- ``GET  /api/v1/newsletters/reports/{date}`` — fetch a specific daily report with all items & document links
"""

from __future__ import annotations

import asyncio
import hmac
from datetime import date
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.firebase_auth import firebase_auth
from app.core.user_context import UserContext, get_authenticated_user_context
from app.db.database import get_session
from app.models_newsletter import DailyReport, NewsletterItem
from app.services.newsletter_pipeline_service import NewsletterPipelineService
from app.utils.logging import get_logger

logger = get_logger(__name__)

router = APIRouter(tags=["newsletters"])


async def _verify_google_oidc_token(token: str) -> Optional[Dict[str, Any]]:
    """Verify a Cloud Scheduler Google OIDC ID token."""
    try:
        from google.auth.transport import requests as google_requests
        from google.oauth2 import id_token

        audience = settings.NEWSLETTER_OIDC_AUDIENCE or None
        claims = await asyncio.to_thread(
            id_token.verify_oauth2_token,
            token,
            google_requests.Request(),
            audience,
        )
        issuer = claims.get("iss", "")
        if issuer not in ("https://accounts.google.com", "accounts.google.com"):
            return None

        expected_sa = (settings.NEWSLETTER_SCHEDULER_SA_EMAIL or "").strip().lower()
        token_email = (claims.get("email") or "").strip().lower()
        if expected_sa and token_email != expected_sa:
            logger.warning(
                "Rejected OIDC caller %s (expected %s)", token_email, expected_sa
            )
            return None

        return claims
    except Exception:
        return None


async def verify_newsletter_job_caller(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_newsletter_job_secret: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """
    Authenticate callers to ``POST /jobs/daily-newsletter-report``.

    Accepts any of:
    1. ``X-Newsletter-Job-Secret`` header matching ``NEWSLETTER_JOB_SECRET``
    2. Cloud Scheduler OIDC Bearer token (verified via Google OIDC)
    3. Valid Firebase Bearer ID token (for manual runs by an authenticated user)
    4. ``DISABLE_AUTH=true`` (local development only)
    """
    # 1. Shared job secret header
    if settings.NEWSLETTER_JOB_SECRET and x_newsletter_job_secret:
        if hmac.compare_digest(x_newsletter_job_secret, settings.NEWSLETTER_JOB_SECRET):
            return {"auth_type": "job_secret", "user_id": None}

    # 2. Bearer token (Google OIDC or Firebase ID token)
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
        if token:
            oidc_claims = await _verify_google_oidc_token(token)
            if oidc_claims is not None:
                return {
                    "auth_type": "oidc",
                    "email": oidc_claims.get("email"),
                    "user_id": None,
                }

            try:
                fb_user = await firebase_auth.verify_id_token(token)
                if fb_user and fb_user.get("uid"):
                    return {
                        "auth_type": "firebase",
                        "user_id": fb_user["uid"],
                        "email": fb_user.get("email"),
                    }
            except Exception as fb_err:
                logger.warning("Firebase Bearer token verification failed for newsletter job: %s", fb_err)

    # 3. Local no-auth development mode
    if settings.DISABLE_AUTH:
        return {"auth_type": "disabled_auth", "user_id": settings.DUMMY_USER}

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Unauthorized: provide Cloud Scheduler OIDC token, Firebase Bearer token, or X-Newsletter-Job-Secret.",
    )


@router.get("/healthz")
async def healthz():
    """Lightweight health check endpoint for Cloud Run / Cloud Scheduler."""
    return {"status": "ok"}


@router.post("/jobs/daily-newsletter-report")
async def run_daily_newsletter_report(
    dry_run: bool = Query(
        default=False,
        description="When true, fetches and summarizes emails without writing to Postgres or modifying Gmail.",
    ),
    report_date: Optional[date] = Query(
        default=None,
        description="Optional override for report date (YYYY-MM-DD). Defaults to today in REPORT_TIMEZONE.",
    ),
    lookback_days: Optional[int] = Query(
        default=None,
        ge=0,
        le=365,
        description="Optional override for Gmail newer_than window in days (defaults to newsletter_config.yaml lookback_days=2; 0 disables).",
    ),
    user_id: Optional[str] = Query(
        default=None,
        description="Optional iCognition user_id to own created Documents (defaults to authenticated user or NEWSLETTER_USER_ID).",
    ),
    caller: Dict[str, Any] = Depends(verify_newsletter_job_caller),
    session: AsyncSession = Depends(get_session),
):
    """
    Fetch unread newsletters from Gmail, summarize them with Gemini into structured
    Tech/Business/Politics stories, store each bullet point as an iCognition Document
    tagged with its newsletter source(s), and archive/label processed Gmail threads.
    """
    effective_user_id = user_id or caller.get("user_id")
    logger.info(
        "Starting daily newsletter job (auth=%s, dry_run=%s, report_date=%s)",
        caller.get("auth_type"),
        dry_run,
        report_date,
    )

    service = NewsletterPipelineService()
    try:
        summary = await service.run(
            session,
            user_id=effective_user_id,
            report_date_override=report_date,
            lookback_days=lookback_days,
            dry_run=dry_run,
        )
        return summary
    except RuntimeError as e:
        logger.error("Newsletter job configuration error: %s", e)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))
    except ValueError as e:
        logger.error("Newsletter job validation error: %s", e)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error("Newsletter job failed unexpectedly: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Daily newsletter pipeline failed: {type(e).__name__}",
        )


@router.get("/api/v1/newsletters/reports")
async def list_newsletter_reports(
    limit: int = Query(default=14, ge=1, le=90),
    user_context: UserContext = Depends(get_authenticated_user_context),
    session: AsyncSession = Depends(get_session),
):
    """List recent daily newsletter reports."""
    res = await session.execute(
        select(DailyReport).order_by(desc(DailyReport.report_date)).limit(limit)
    )
    reports = res.scalars().all()
    return {
        "reports": [
            {
                "id": r.id,
                "report_date": r.report_date.isoformat(),
                "headline_summary": r.headline_summary,
                "threads_count": r.threads_count,
                "items_count": len((r.raw_json or {}).get("items") or []),
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in reports
        ]
    }


@router.get("/api/v1/newsletters/reports/{report_date}")
async def get_newsletter_report(
    report_date: date,
    user_context: UserContext = Depends(get_authenticated_user_context),
    session: AsyncSession = Depends(get_session),
):
    """Get a single daily newsletter report with all digested items and linked Document IDs."""
    res = await session.execute(
        select(DailyReport).where(DailyReport.report_date == report_date)
    )
    report = res.scalar_one_or_none()
    if report is None:
        raise HTTPException(status_code=404, detail=f"No newsletter report for {report_date}")

    items_res = await session.execute(
        select(NewsletterItem)
        .where(NewsletterItem.report_id == report.id)
        .order_by(NewsletterItem.id.asc())
    )
    items = items_res.scalars().all()

    return {
        "id": report.id,
        "report_date": report.report_date.isoformat(),
        "headline_summary": report.headline_summary,
        "threads_count": report.threads_count,
        "items": [
            {
                "id": item.id,
                "document_id": item.document_id,
                "category": item.category,
                "title": item.title,
                "summary": item.summary,
                "sources": item.sources,
                "newsletter_sources": item.newsletter_sources,
                "thread_ids": item.thread_ids,
            }
            for item in items
        ],
    }

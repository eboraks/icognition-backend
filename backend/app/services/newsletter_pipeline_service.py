"""
Daily Newsletter Pipeline Service.

End-to-end flow:
1. Query Gmail for unread inbox threads matching ``newsletter_config.yaml``.
2. Filter out any ``thread_id`` already stored in ``processed_threads``.
3. Fetch full bodies with URL-preserving HTML→Markdown parsing.
4. Summarize with Gemini (configured via ``agent_config.yaml`` ``newsletter`` role,
   defaulting to Gemini 4 Neon via ``GEMINI_REASONING_MODEL``) using Structured Outputs
   and YAML prompts (``backend/agent/prompts/newsletter.yaml``). Chunks & merges
   automatically for large batches.
5. Validate every returned source URL verbatim against URLs extracted from the batch,
   and derive canonical ``newsletter_sources`` tags per bullet item.
6. Inside a SINGLE PostgreSQL transaction (BEFORE mutating Gmail):
   - Upsert ``daily_reports`` for ``report_date`` (safe idempotent same-day rerun)
   - Create one iCognition ``Document`` per bullet item (grouped under
     ``site_name="Newsletter"`` with newsletter source & category tags/labels in
     ``authors``, ``metadata_keywords``, and ``document_metadata``)
   - Insert ``newsletter_items`` linked to ``document_id``
   - Insert ``processed_threads`` (``gmail_updated=False``)
7. Only AFTER DB commit succeeds (unless ``dry_run=True``):
   - Archive & label each processed thread in Gmail and mark ``gmail_updated=True``
   - Generate vector embeddings for each created ``Document`` so chat RAG,
     library search, and Discovery Hub immediately include every newsletter story.
"""

from __future__ import annotations

import asyncio
import html as html_lib
import json
import re
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, List, Literal, Optional, Sequence, Set
from zoneinfo import ZoneInfo

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models import Document, User
from app.models_newsletter import DailyReport, NewsletterItem, ProcessedThread
from app.services.agent_config_service import build_chat_model
from app.services.embedding_service import get_embedding_service
from app.services.gmail_service import (
    FetchedThread,
    GmailClient,
    NewsletterPipelineConfig,
    get_newsletter_config,
)
from app.services.prompt_service import get_prompt
from app.services.prompt_utils import PromptType
from app.utils.langfuse_worker import get_langfuse_handler
from app.utils.logging import get_logger

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Structured Output Pydantic Schema (matches newsletter_pipeline_spec.md)
# ---------------------------------------------------------------------------


class NewsletterSourceLink(BaseModel):
    label: str = Field(description="Short publisher or source label (e.g. 'Anthropic', 'WSJ')")
    url: str = Field(description="Verbatim source URL copied from the newsletter email")


class NewsletterItemSchema(BaseModel):
    category: Literal["Tech", "Business", "Politics"]
    title: str = Field(description="Concise headline for this story")
    summary: str = Field(description="1–3 crisp, information-dense sentences with numbers, entities, and dates")
    sources: List[NewsletterSourceLink] = Field(min_length=1)
    newsletter_sources: List[str] = Field(
        default_factory=list,
        description="Canonical newsletter source label(s) from NEWSLETTER_SOURCE headers (e.g. ['TLDR', 'Latent Space'])",
    )
    thread_ids: List[str] = Field(default_factory=list)


class DailyNewsletterReportSchema(BaseModel):
    report_date: str = Field(description="YYYY-MM-DD in report timezone")
    headline_summary: str = Field(description="2–3 sentence executive overview of the day")
    items: List[NewsletterItemSchema] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# URL Verification Guardrail & Newsletter Source Tagging
# ---------------------------------------------------------------------------


def _normalize_url_for_match(url: str) -> str:
    return html_lib.unescape((url or "").strip()).rstrip("/")


def validate_and_enrich_report(
    report: DailyNewsletterReportSchema,
    threads: Sequence[FetchedThread],
) -> tuple[DailyNewsletterReportSchema, int]:
    """
    1. Enforce URL grounding: every ``source.url`` must be HTTP(S) and match a URL
       extracted from the fetched email batch (verbatim URL preserved).
    2. Derive canonical ``newsletter_sources`` tags from contributing ``thread_ids``
       (and URL provenance fallback) so every bullet reliably carries its
       newsletter source tag(s).
    Returns ``(validated_report, dropped_urls_count)``.
    """
    # Map normalized URL → verbatim URL and normalized URL → set of thread_ids
    norm_to_verbatim: Dict[str, str] = {}
    url_to_threads: Dict[str, List[str]] = {}
    thread_to_source: Dict[str, str] = {}

    for t in threads:
        thread_to_source[t.thread_id] = t.newsletter_source
        for raw_u in t.extracted_urls:
            norm = _normalize_url_for_match(raw_u)
            norm_to_verbatim.setdefault(norm, raw_u)
            url_to_threads.setdefault(norm, [])
            if t.thread_id not in url_to_threads[norm]:
                url_to_threads[norm].append(t.thread_id)

    valid_items: List[NewsletterItemSchema] = []
    dropped_urls = 0

    for item in report.items:
        # 1. Validate & deduplicate source URLs
        kept_sources: List[NewsletterSourceLink] = []
        seen_norms: Set[str] = set()
        inferred_tids: List[str] = []

        for src in item.sources:
            raw_url = (src.url or "").strip()
            if not (raw_url.startswith("http://") or raw_url.startswith("https://")):
                dropped_urls += 1
                continue
            norm = _normalize_url_for_match(raw_url)
            if norm not in norm_to_verbatim:
                dropped_urls += 1
                logger.warning(
                    "Stripped ungrounded newsletter URL for item %r: %s",
                    item.title[:80],
                    raw_url[:120],
                )
                continue
            if norm in seen_norms:
                continue
            seen_norms.add(norm)
            verbatim_url = norm_to_verbatim[norm]
            kept_sources.append(
                NewsletterSourceLink(
                    label=(src.label or "Source").strip(),
                    url=verbatim_url,
                )
            )
            for tid in url_to_threads.get(norm, []):
                if tid not in inferred_tids:
                    inferred_tids.append(tid)

        if not kept_sources:
            logger.warning(
                "Skipping newsletter item %r because no verified source URLs remained",
                item.title[:80],
            )
            continue

        # 2. Reconcile thread_ids (keep only real batch thread_ids + inferred URL provenance)
        valid_tids: List[str] = []
        for tid in item.thread_ids:
            if tid in thread_to_source and tid not in valid_tids:
                valid_tids.append(tid)
        for tid in inferred_tids:
            if tid not in valid_tids:
                valid_tids.append(tid)

        # 3. Derive canonical newsletter source tags deterministically from threads
        nl_sources: List[str] = []
        for tid in valid_tids:
            label = thread_to_source.get(tid)
            if label and label not in nl_sources:
                nl_sources.append(label)
        # Include any extra LLM-reported labels only if deterministic lookup came up empty
        if not nl_sources:
            for lbl in item.newsletter_sources:
                cleaned = (lbl or "").strip()
                if cleaned and cleaned not in nl_sources:
                    nl_sources.append(cleaned)
        if not nl_sources:
            nl_sources = ["Newsletter"]

        valid_items.append(
            NewsletterItemSchema(
                category=item.category,
                title=item.title.strip(),
                summary=item.summary.strip(),
                sources=kept_sources,
                newsletter_sources=nl_sources,
                thread_ids=valid_tids,
            )
        )

    validated = DailyNewsletterReportSchema(
        report_date=report.report_date,
        headline_summary=report.headline_summary.strip(),
        items=valid_items,
    )
    return validated, dropped_urls


# ---------------------------------------------------------------------------
# Prompt Formatting & Batch Chunking
# ---------------------------------------------------------------------------


def _format_thread_block(t: FetchedThread) -> str:
    return (
        "---\n"
        f"THREAD_ID: {t.thread_id}\n"
        f"NEWSLETTER_SOURCE: {t.newsletter_source}\n"
        f"SENDER: {t.sender}\n"
        f"SUBJECT: {t.subject}\n"
        f"DATE: {t.date_utc_iso}\n\n"
        f"BODY:\n{t.body_markdown}\n"
        "---"
    )


def chunk_threads_by_chars(
    threads: Sequence[FetchedThread],
    max_batch_chars: int,
) -> List[List[FetchedThread]]:
    """Group threads into chunks whose formatted text fits within ``max_batch_chars``."""
    chunks: List[List[FetchedThread]] = []
    current: List[FetchedThread] = []
    current_len = 0

    for t in threads:
        block_len = len(_format_thread_block(t)) + 2
        if current and current_len + block_len > max_batch_chars:
            chunks.append(current)
            current = [t]
            current_len = block_len
        else:
            current.append(t)
            current_len += block_len

    if current:
        chunks.append(current)
    return chunks


# ---------------------------------------------------------------------------
# Document Rendering Helpers (one iCognition Document per bullet point)
# ---------------------------------------------------------------------------


def _build_item_tags(item: NewsletterItemSchema, smart_folder_name: str) -> List[str]:
    """Ordered, deduplicated tag list: [smart_folder_name, category, *newsletter_sources]."""
    tags: List[str] = []
    for candidate in [smart_folder_name, item.category, *item.newsletter_sources]:
        val = (candidate or "").strip()
        if val and val not in tags:
            tags.append(val)
    return tags


def _render_item_markdown(
    item: NewsletterItemSchema,
    report_date_str: str,
) -> str:
    source_links = ", ".join(f"[{s.label}]({s.url})" for s in item.sources)
    nl_badges = ", ".join(item.newsletter_sources)
    lines = [
        f"## {item.title}",
        "",
        f"**Category:** {item.category} · **Newsletter:** {nl_badges} · **Date:** {report_date_str}",
        "",
        item.summary,
        "",
        f"**Sources:** {source_links}",
    ]
    return "\n".join(lines)


def _render_item_plain_content(
    item: NewsletterItemSchema,
    report_date_str: str,
) -> str:
    nl_badges = ", ".join(item.newsletter_sources)
    sources_text = "\n".join(f"- {s.label}: {s.url}" for s in item.sources)
    return (
        f"{item.title}\n\n"
        f"Category: {item.category}\n"
        f"Newsletter Source: {nl_badges}\n"
        f"Report Date: {report_date_str}\n\n"
        f"{item.summary}\n\n"
        f"Sources:\n{sources_text}"
    )


def _make_document_from_item(
    item: NewsletterItemSchema,
    *,
    user_id: str,
    report_date: date,
    smart_folder_name: str,
) -> Document:
    report_date_str = report_date.isoformat()
    tags = _build_item_tags(item, smart_folder_name)
    primary_url = item.sources[0].url
    # document.publication_date is TIMESTAMP WITHOUT TIME ZONE (asyncpg requires offset-naive datetime)
    pub_dt = datetime(report_date.year, report_date.month, report_date.day)

    return Document(
        user_id=user_id,
        title=item.title[:500],
        url=primary_url,
        source_type="newsletter",
        content_type=item.category,
        content_source="newsletter",
        authors=", ".join(item.newsletter_sources),
        metadata_keywords=", ".join(tags),
        metadata_description=item.summary[:500],
        site_name=smart_folder_name,
        content=_render_item_plain_content(item, report_date_str),
        ai_is_about=f"[{item.category}] {item.summary}",
        ai_markdown_content=_render_item_markdown(item, report_date_str),
        publication_date=pub_dt,
        document_metadata={
            "source_kind": "newsletter",
            "report_date": report_date_str,
            "category": item.category,
            "newsletter_sources": list(item.newsletter_sources),
            "tags": tags,
            "sources": [s.model_dump() for s in item.sources],
            "thread_ids": list(item.thread_ids),
        },
    )


# ---------------------------------------------------------------------------
# Pipeline Service
# ---------------------------------------------------------------------------


class NewsletterPipelineService:
    """Orchestrates fetching, summarizing, persisting, and archiving daily newsletters."""

    def __init__(
        self,
        *,
        gmail_client: Optional[GmailClient] = None,
        config: Optional[NewsletterPipelineConfig] = None,
        summarizer: Optional[
            Callable[[Sequence[FetchedThread], str, str], Any]
        ] = None,
    ):
        self.cfg = config or get_newsletter_config()
        self.gmail = gmail_client or GmailClient()
        self._custom_summarizer = summarizer

    async def _resolve_owner_user_id(
        self,
        db_session: AsyncSession,
        explicit_user_id: Optional[str] = None,
    ) -> str:
        """
        Resolve which iCognition user owns ingested newsletter Documents:
        1. Explicit ``user_id`` query param or optional ``NEWSLETTER_USER_ID`` env override
        2. Automatic lookup matching the authenticated Gmail profile email to ``users.email``
        3. Best-effort fallback to ``DUMMY_USER`` (if present in ``users``) or first active user
        """
        # 1. Explicit caller override or configured NEWSLETTER_USER_ID must exist
        strict_candidate = explicit_user_id or settings.NEWSLETTER_USER_ID
        if strict_candidate:
            result = await db_session.execute(select(User.id).where(User.id == strict_candidate))
            found = result.scalar_one_or_none()
            if found:
                return found
            raise ValueError(
                f"Configured newsletter owner user_id={strict_candidate!r} does not exist in users table."
            )

        # 2. Automatic match via authenticated Gmail inbox email -> users.email
        try:
            gmail_email = await self.gmail.get_profile_email()
            if gmail_email:
                result = await db_session.execute(
                    select(User.id).where(func.lower(User.email) == gmail_email.lower()).limit(1)
                )
                found = result.scalar_one_or_none()
                if found:
                    logger.info(
                        "Matched Gmail profile %s to iCognition user_id=%s",
                        gmail_email,
                        found,
                    )
                    return found
                logger.warning(
                    "Gmail profile email %s not found in users table; falling back",
                    gmail_email,
                )
        except Exception as e:
            logger.warning("Could not look up Gmail profile email for user matching: %s", e)

        # 3. Best-effort check of DUMMY_USER (only if it actually exists in users)
        if settings.DUMMY_USER:
            result = await db_session.execute(select(User.id).where(User.id == settings.DUMMY_USER))
            found = result.scalar_one_or_none()
            if found:
                return found

        # 4. Single-user fallback: pick the first active user in users table
        result = await db_session.execute(
            select(User.id).where(User.is_active == True).order_by(User.created_at.asc()).limit(1)  # noqa: E712
        )
        found = result.scalar_one_or_none()
        if not found:
            raise ValueError(
                "No target user found for newsletter documents. Set NEWSLETTER_USER_ID env var."
            )
        return found

    async def _summarize_chunk_with_gemini(
        self,
        threads: Sequence[FetchedThread],
        report_date_str: str,
        tz_name: str,
    ) -> DailyNewsletterReportSchema:
        prompt_obj = get_prompt(PromptType.NEWSLETTER_DAILY_REPORT.value)
        if not prompt_obj or not prompt_obj.system_prompt or not prompt_obj.user_prompt:
            raise ValueError(
                f"Missing prompt '{PromptType.NEWSLETTER_DAILY_REPORT.value}'. "
                "Add it to backend/agent/prompts/newsletter.yaml"
            )

        threads_block = "\n\n".join(_format_thread_block(t) for t in threads)
        user_text = prompt_obj.user_prompt.format(
            report_date=report_date_str,
            timezone=tz_name,
            thread_count=len(threads),
            threads_block=threads_block,
        )

        lf_handler = get_langfuse_handler()
        callbacks = [lf_handler] if lf_handler else None

        llm, model_spec, thinking = build_chat_model(
            role="newsletter",
            temperature=0.1,
            max_output_tokens=16384,
            callbacks=callbacks,
        )
        logger.info(
            "Summarizing %d newsletter thread(s) with model=%s thinking=%s",
            len(threads),
            model_spec.resolved_model_id(),
            thinking,
        )

        structured_llm = llm.with_structured_output(
            DailyNewsletterReportSchema, method="json_schema"
        )
        result = await structured_llm.ainvoke(
            [
                SystemMessage(content=prompt_obj.system_prompt),
                HumanMessage(content=user_text),
            ],
            config={"run_name": PromptType.NEWSLETTER_DAILY_REPORT.value},
        )
        if isinstance(result, DailyNewsletterReportSchema):
            return result
        return DailyNewsletterReportSchema.model_validate(result)

    async def _merge_chunks_with_gemini(
        self,
        partials: Sequence[DailyNewsletterReportSchema],
        report_date_str: str,
        tz_name: str,
    ) -> DailyNewsletterReportSchema:
        prompt_obj = get_prompt(PromptType.NEWSLETTER_MERGE_PASS.value)
        if not prompt_obj or not prompt_obj.system_prompt or not prompt_obj.user_prompt:
            raise ValueError(
                f"Missing prompt '{PromptType.NEWSLETTER_MERGE_PASS.value}'. "
                "Add it to backend/agent/prompts/newsletter.yaml"
            )

        chunks_json = json.dumps([p.model_dump() for p in partials], indent=2)
        user_text = prompt_obj.user_prompt.format(
            report_date=report_date_str,
            timezone=tz_name,
            chunk_count=len(partials),
            chunks_json=chunks_json,
        )

        lf_handler = get_langfuse_handler()
        callbacks = [lf_handler] if lf_handler else None
        llm, _, _ = build_chat_model(
            role="newsletter",
            temperature=0.1,
            max_output_tokens=16384,
            callbacks=callbacks,
        )
        structured_llm = llm.with_structured_output(
            DailyNewsletterReportSchema, method="json_schema"
        )
        result = await structured_llm.ainvoke(
            [
                SystemMessage(content=prompt_obj.system_prompt),
                HumanMessage(content=user_text),
            ],
            config={"run_name": PromptType.NEWSLETTER_MERGE_PASS.value},
        )
        if isinstance(result, DailyNewsletterReportSchema):
            return result
        return DailyNewsletterReportSchema.model_validate(result)

    async def summarize_threads(
        self,
        threads: Sequence[FetchedThread],
        report_date_str: str,
        tz_name: str,
    ) -> DailyNewsletterReportSchema:
        """Summarize threads (chunking & merging automatically for large batches)."""
        if self._custom_summarizer is not None:
            return await self._custom_summarizer(threads, report_date_str, tz_name)

        chunks = chunk_threads_by_chars(threads, self.cfg.max_batch_chars)
        if len(chunks) == 1:
            return await self._summarize_chunk_with_gemini(chunks[0], report_date_str, tz_name)

        logger.info(
            "Batch exceeds max_batch_chars (%d); splitting %d threads into %d chunks",
            self.cfg.max_batch_chars,
            len(threads),
            len(chunks),
        )
        partials: List[DailyNewsletterReportSchema] = []
        for idx, chunk in enumerate(chunks, 1):
            logger.info("Summarizing newsletter chunk %d/%d (%d threads)", idx, len(chunks), len(chunk))
            partial = await self._summarize_chunk_with_gemini(chunk, report_date_str, tz_name)
            partials.append(partial)

        return await self._merge_chunks_with_gemini(partials, report_date_str, tz_name)

    async def run(
        self,
        db_session: AsyncSession,
        *,
        user_id: Optional[str] = None,
        report_date_override: Optional[date] = None,
        lookback_days: Optional[int] = None,
        dry_run: bool = False,
        generate_embeddings: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        Execute the daily newsletter pipeline end-to-end.

        Returns a JSON-serializable summary dict:
        ``{status, date, report_id, threads_found, threads_processed, skipped, items_saved,
        documents_created, document_ids, dropped_urls, gmail_updated_count, dry_run}``
        """
        tz = ZoneInfo(self.cfg.timezone)
        target_date = report_date_override or datetime.now(tz).date()
        report_date_str = target_date.isoformat()

        # 0. Resolve owner user BEFORE fetching/summarizing so misconfig fails fast
        owner_user_id: Optional[str] = None
        if not dry_run:
            owner_user_id = await self._resolve_owner_user_id(
                db_session, explicit_user_id=user_id
            )

        # 1. Query Gmail for unread emails carrying the configured Newsletters label
        query = self.cfg.build_gmail_query(lookback_days_override=lookback_days)
        all_thread_ids = await self.gmail.list_thread_ids(query)
        logger.info("Gmail query %r matched %d unread newsletter thread(s)", query, len(all_thread_ids))

        if not all_thread_ids:
            return {
                "status": "no_new_newsletters",
                "date": report_date_str,
                "threads_found": 0,
                "threads_processed": 0,
                "skipped": 0,
                "items_saved": 0,
                "documents_created": 0,
                "document_ids": [],
                "dry_run": dry_run,
            }

        # 2. Idempotency check against processed_threads
        existing_res = await db_session.execute(
            select(ProcessedThread.thread_id).where(ProcessedThread.thread_id.in_(all_thread_ids))
        )
        already_processed: Set[str] = set(existing_res.scalars().all())
        new_thread_ids = [tid for tid in all_thread_ids if tid not in already_processed]
        skipped_count = len(already_processed)

        if not new_thread_ids:
            logger.info(
                "All %d matched thread(s) were already recorded in processed_threads",
                len(all_thread_ids),
            )
            return {
                "status": "no_new_newsletters",
                "date": report_date_str,
                "threads_found": len(all_thread_ids),
                "threads_processed": 0,
                "skipped": skipped_count,
                "items_saved": 0,
                "documents_created": 0,
                "document_ids": [],
                "dry_run": dry_run,
            }

        if self.cfg.max_threads_per_run > 0 and len(new_thread_ids) > self.cfg.max_threads_per_run:
            logger.warning(
                "Capping batch from %d new threads to max_threads_per_run=%d",
                len(new_thread_ids),
                self.cfg.max_threads_per_run,
            )
            new_thread_ids = new_thread_ids[: self.cfg.max_threads_per_run]

        # 3. Fetch full threads concurrently with URL-preserving Markdown parsing
        sem = asyncio.Semaphore(5)

        async def _fetch_one(tid: str) -> FetchedThread:
            async with sem:
                return await self.gmail.fetch_thread(tid, cfg=self.cfg)

        fetched_threads: List[FetchedThread] = list(
            await asyncio.gather(*(_fetch_one(tid) for tid in new_thread_ids))
        )

        # 4. Summarize via Gemini (Structured Outputs) & validate URLs + tags
        raw_report = await self.summarize_threads(fetched_threads, report_date_str, self.cfg.timezone)
        raw_report.report_date = report_date_str
        validated_report, dropped_urls = validate_and_enrich_report(raw_report, fetched_threads)

        if dry_run:
            return {
                "status": "dry_run",
                "date": report_date_str,
                "threads_found": len(all_thread_ids),
                "threads_processed": len(fetched_threads),
                "skipped": skipped_count,
                "items_saved": len(validated_report.items),
                "documents_created": 0,
                "document_ids": [],
                "dropped_urls": dropped_urls,
                "preview": validated_report.model_dump(),
                "dry_run": True,
            }

        # 5. Single PostgreSQL transaction: daily_reports + Documents + newsletter_items + processed_threads
        assert owner_user_id is not None
        existing_report_res = await db_session.execute(
            select(DailyReport).where(DailyReport.report_date == target_date)
        )
        report_row = existing_report_res.scalar_one_or_none()
        serialized_batch = validated_report.model_dump()

        if report_row is None:
            report_row = DailyReport(
                report_date=target_date,
                headline_summary=validated_report.headline_summary,
                threads_count=len(fetched_threads),
                raw_json=serialized_batch,
            )
            db_session.add(report_row)
            await db_session.flush()
        else:
            # Same-day rerun: append new items & increment thread count without duplicating prior threads
            prev_raw = dict(report_row.raw_json or {})
            prev_items = list(prev_raw.get("items") or [])
            prev_raw["items"] = prev_items + list(serialized_batch.get("items") or [])
            if validated_report.headline_summary:
                prev_raw["headline_summary"] = validated_report.headline_summary
                report_row.headline_summary = validated_report.headline_summary
            report_row.threads_count = (report_row.threads_count or 0) + len(fetched_threads)
            report_row.raw_json = prev_raw
            report_row.updated_at = datetime.now(timezone.utc)
            await db_session.flush()

        created_docs: List[Document] = []
        for item in validated_report.items:
            doc = _make_document_from_item(
                item,
                user_id=owner_user_id,
                report_date=target_date,
                smart_folder_name=self.cfg.smart_folder_name,
            )
            db_session.add(doc)
            await db_session.flush()  # obtain doc.id
            created_docs.append(doc)

            nl_item = NewsletterItem(
                report_id=report_row.id,
                document_id=doc.id,
                category=item.category,
                title=item.title,
                summary=item.summary,
                sources=[s.model_dump() for s in item.sources],
                newsletter_sources=list(item.newsletter_sources),
                thread_ids=list(item.thread_ids),
            )
            db_session.add(nl_item)

        for t in fetched_threads:
            db_session.add(
                ProcessedThread(
                    thread_id=t.thread_id,
                    report_id=report_row.id,
                    sender=t.sender,
                    newsletter_source=t.newsletter_source,
                    subject=t.subject,
                    received_at=t.received_at,
                    gmail_updated=False,
                )
            )

        # Commit atomically BEFORE mutating Gmail
        await db_session.commit()
        created_doc_ids = [d.id for d in created_docs if d.id is not None]
        logger.info(
            "Committed daily newsletter report id=%s date=%s: %d threads, %d items/documents",
            report_row.id,
            report_date_str,
            len(fetched_threads),
            len(created_doc_ids),
        )

        # 7. Post-commit: mark read, archive, and ensure Newsletters label on each processed thread
        gmail_updated_count = 0
        for t in fetched_threads:
            try:
                await self.gmail.archive_and_label_thread(
                    t.thread_id,
                    self.cfg.newsletters_label_id,
                    label_name=self.cfg.newsletters_label_name,
                )
                pt_res = await db_session.execute(
                    select(ProcessedThread).where(ProcessedThread.thread_id == t.thread_id)
                )
                pt_row = pt_res.scalar_one_or_none()
                if pt_row is not None:
                    pt_row.gmail_updated = True
                gmail_updated_count += 1
            except Exception as gmail_err:
                logger.error(
                    "Failed to update Gmail thread %s (DB already committed): %s",
                    t.thread_id,
                    gmail_err,
                )
        if gmail_updated_count > 0:
            await db_session.commit()

        # 8. Post-commit: generate embeddings so chat RAG & library search find every bullet
        should_embed = (
            self.cfg.generate_embeddings if generate_embeddings is None else generate_embeddings
        )
        embedded_count = 0
        if should_embed and created_docs:
            emb_svc = get_embedding_service()
            for doc in created_docs:
                try:
                    await emb_svc.generate_and_store_document_embeddings(
                        session=db_session,
                        document=doc,
                        user_id=owner_user_id,
                    )
                    embedded_count += 1
                except Exception as emb_err:
                    logger.error(
                        "Failed to generate embeddings for newsletter doc %s: %s",
                        doc.id,
                        emb_err,
                    )
            if embedded_count > 0:
                await db_session.commit()

        return {
            "status": "ok",
            "date": report_date_str,
            "report_id": report_row.id,
            "threads_found": len(all_thread_ids),
            "threads_processed": len(fetched_threads),
            "skipped": skipped_count,
            "items_saved": len(validated_report.items),
            "documents_created": len(created_doc_ids),
            "document_ids": created_doc_ids,
            "embedded_count": embedded_count,
            "dropped_urls": dropped_urls,
            "gmail_updated_count": gmail_updated_count,
            "dry_run": False,
        }

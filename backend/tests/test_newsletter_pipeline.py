"""
Unit tests for the Daily Newsletter Pipeline:
- YAML config loading, Gmail query generation, and sender -> newsletter source tag mapping
- HTML -> Markdown conversion preserving inline <a href> URLs & TLDR numbered footer links
- URL verification guardrail (strips hallucinated URLs, preserves verbatim email URLs)
- Deterministic newsletter source tag derivation across merged multi-newsletter stories
- Batch chunking when emails exceed max_batch_chars
- End-to-end pipeline run with mocked Gmail + mocked Gemini + in-memory/SQLite DB mock:
  - Idempotency (skips already-processed threads)
  - One iCognition Document per bullet point under site_name='Newsletter' with tags/labels
  - Gmail archive/label called ONLY AFTER DB commit succeeds
  - Same-day rerun appends new items without duplicating prior threads
"""

from __future__ import annotations

import base64
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Sequence
from unittest.mock import AsyncMock

import pytest

from app.models import Document, User
from app.models_newsletter import DailyReport, NewsletterItem, ProcessedThread
from app.services.agent_config_service import build_chat_model, reload_agent_config
from app.services.gmail_service import (
    FetchedThread,
    extract_urls_from_text,
    get_newsletter_config,
    html_to_markdown_with_urls,
    parse_gmail_thread,
)
from app.services.newsletter_pipeline_service import (
    DailyNewsletterReportSchema,
    NewsletterItemSchema,
    NewsletterPipelineService,
    NewsletterSourceLink,
    _make_document_from_item,
    chunk_threads_by_chars,
    validate_and_enrich_report,
)
from app.services.prompt_service import get_prompt
from app.services.prompt_utils import PromptType


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii")


# ---------------------------------------------------------------------------
# 1. YAML config, prompts & Neon model role
# ---------------------------------------------------------------------------


def test_newsletter_yaml_config_and_prompts():
    cfg = get_newsletter_config()
    query = cfg.build_gmail_query()
    assert query == "label:Newsletters is:unread newer_than:2d"
    assert cfg.build_gmail_query(lookback_days_override=0) == "label:Newsletters is:unread"
    assert "from:" not in query
    assert "in:inbox" not in query
    assert cfg.newsletters_label_name == "Newsletters"
    assert cfg.smart_folder_name == "Newsletter"

    # Sender -> newsletter display tag resolution (optional overrides + automatic fallback)
    assert cfg.resolve_newsletter_label("TLDR <dan@tldrnewsletter.com>") == "TLDR"
    assert cfg.resolve_newsletter_label("Latent Space <lspace@mail.beehiiv.com>") == "Latent Space"
    assert cfg.resolve_newsletter_label("Ask Haviv Anything <askhavivanything@creator.patreon.com>") == "Ask Haviv Anything"
    assert cfg.resolve_newsletter_label("The Free Press <bariweiss@thefp.com>") == "The Free Press"
    # Any new newsletter tagged via Gmail rules automatically resolves from display name or domain
    assert cfg.resolve_newsletter_label("Morning Brew <crew@morningbrew.com>") == "Morning Brew"
    assert cfg.resolve_newsletter_label("editor@mail.semianalysis.com") == "Semianalysis"

    # Prompts load from backend/agent/prompts/newsletter.yaml (never hardcoded)
    daily_prompt = get_prompt(PromptType.NEWSLETTER_DAILY_REPORT.value)
    merge_prompt = get_prompt(PromptType.NEWSLETTER_MERGE_PASS.value)
    assert daily_prompt is not None and daily_prompt.system_prompt and daily_prompt.user_prompt
    assert merge_prompt is not None and merge_prompt.system_prompt and merge_prompt.user_prompt


def test_newsletter_model_role_uses_gemini_reasoning_model(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_REASONING_MODEL", "gemini-4-neon")
    reload_agent_config()

    llm, spec, thinking = build_chat_model(role="newsletter")
    assert spec.id == "neon"
    assert llm.model == "gemini-4-neon"
    assert thinking == "high"


# ---------------------------------------------------------------------------
# 2. Email HTML -> Markdown & URL extraction (inline + numbered footer)
# ---------------------------------------------------------------------------


def test_html_to_markdown_preserves_inline_links_and_strips_scripts():
    raw_html = """
    <html><head><style>.x{color:red}</style><script>alert(1)</script></head>
    <body>
      <span style="display:none">hidden preheader</span>
      <h2>Big AI Launch</h2>
      <p>Anthropic released <a href="https://www.anthropic.com/claude-opus-5-6">Claude Opus 5.6</a> today.</p>
      <ul><li>Read more at <a href="https://venturebeat.com/story?utm_source=tldrnewsletter">VentureBeat</a>.</li></ul>
    </body></html>
    """
    md, urls = html_to_markdown_with_urls(raw_html)
    assert "alert(1)" not in md
    assert "hidden preheader" not in md
    assert "[Claude Opus 5.6](https://www.anthropic.com/claude-opus-5-6)" in md
    assert "[VentureBeat](https://venturebeat.com/story?utm_source=tldrnewsletter)" in md
    assert "https://www.anthropic.com/claude-opus-5-6" in urls
    assert "https://venturebeat.com/story?utm_source=tldrnewsletter" in urls


def test_parse_gmail_thread_merges_html_and_tldr_plain_footer_urls():
    raw_thread = {
        "id": "thread_tldr_1",
        "messages": [
            {
                "id": "m1",
                "internalDate": "1797942600000",
                "payload": {
                    "mimeType": "multipart/alternative",
                    "headers": [
                        {"name": "From", "value": "TLDR <dan@tldrnewsletter.com>"},
                        {"name": "Subject", "value": "TLDR Daily — Dec 22"},
                        {"name": "Date", "value": "Tue, 22 Dec 2026 07:30:00 -0500"},
                    ],
                    "parts": [
                        {
                            "mimeType": "text/plain",
                            "body": {
                                "data": _b64(
                                    "Starship Flight 16 caught booster [8].\n\nLinks:\n[8] https://www.engadget.com/spacex-flight-16/"
                                )
                            },
                        },
                        {
                            "mimeType": "text/html",
                            "body": {
                                "data": _b64(
                                    '<p>Anthropic launch <a href="https://www.anthropic.com/opus">Anthropic</a></p>'
                                )
                            },
                        },
                    ],
                },
            }
        ],
    }

    fetched = parse_gmail_thread(raw_thread)
    assert fetched.thread_id == "thread_tldr_1"
    assert fetched.newsletter_source == "TLDR"
    assert "https://www.anthropic.com/opus" in fetched.extracted_urls
    assert "https://www.engadget.com/spacex-flight-16/" in fetched.extracted_urls
    assert "https://www.engadget.com/spacex-flight-16/" in fetched.body_markdown


# ---------------------------------------------------------------------------
# 3. URL Verification Guardrail & Newsletter Source Tag Derivation
# ---------------------------------------------------------------------------


def test_validate_and_enrich_report_strips_hallucinated_urls_and_tags_sources():
    threads = [
        FetchedThread(
            thread_id="t_tldr",
            sender="TLDR <dan@tldrnewsletter.com>",
            newsletter_source="TLDR",
            subject="TLDR",
            received_at=datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc),
            body_markdown="...",
            extracted_urls={"https://www.anthropic.com/opus-5-6"},
        ),
        FetchedThread(
            thread_id="t_ls",
            sender="Latent Space <lspace@mail.beehiiv.com>",
            newsletter_source="Latent Space",
            subject="AINews",
            received_at=datetime(2026, 12, 22, 12, 5, tzinfo=timezone.utc),
            body_markdown="...",
            extracted_urls={"https://lspace.beehiiv.com/p/ainews-opus"},
        ),
    ]

    raw = DailyNewsletterReportSchema(
        report_date="2026-12-22",
        headline_summary="Major model pricing drop.",
        items=[
            NewsletterItemSchema(
                category="Tech",
                title="Claude Opus 5.6 Launch",
                summary="Anthropic released Opus 5.6 at 10x lower task cost.",
                sources=[
                    NewsletterSourceLink(label="Anthropic", url="https://www.anthropic.com/opus-5-6"),
                    NewsletterSourceLink(label="Latent Space", url="https://lspace.beehiiv.com/p/ainews-opus"),
                    NewsletterSourceLink(label="Hallucinated", url="https://evil.example.com/fake"),
                ],
                newsletter_sources=[],  # intentionally empty to verify deterministic enrichment
                thread_ids=["t_tldr", "t_ls"],
            ),
            NewsletterItemSchema(
                category="Business",
                title="Completely Hallucinated Story",
                summary="Fake story with only invalid URL.",
                sources=[NewsletterSourceLink(label="Fake", url="https://not-in-emails.com/x")],
                newsletter_sources=["TLDR"],
                thread_ids=["t_tldr"],
            ),
        ],
    )

    validated, dropped = validate_and_enrich_report(raw, threads)
    assert dropped == 2
    assert len(validated.items) == 1

    item = validated.items[0]
    assert [s.url for s in item.sources] == [
        "https://www.anthropic.com/opus-5-6",
        "https://lspace.beehiiv.com/p/ainews-opus",
    ]
    # Deterministically tagged with both contributing newsletters
    assert item.newsletter_sources == ["TLDR", "Latent Space"]

    # Document builder maps Smart Folder + newsletter source tags cleanly
    doc = _make_document_from_item(
        item,
        user_id="user_123",
        report_date=date(2026, 12, 22),
        smart_folder_name="Newsletter",
    )
    assert doc.site_name == "Newsletter"
    assert doc.source_type == "newsletter"
    assert doc.content_type == "Tech"
    assert doc.authors == "TLDR, Latent Space"
    assert doc.metadata_keywords == "Newsletter, Tech, TLDR, Latent Space"
    assert doc.document_metadata["newsletter_sources"] == ["TLDR", "Latent Space"]
    assert doc.document_metadata["tags"] == ["Newsletter", "Tech", "TLDR", "Latent Space"]
    assert doc.publication_date.tzinfo is None


def test_chunk_threads_splits_large_batches():
    t1 = FetchedThread("t1", "a@tldrnewsletter.com", "TLDR", "S1", None, "A" * 500, set())
    t2 = FetchedThread("t2", "b@tldrnewsletter.com", "TLDR", "S2", None, "B" * 500, set())
    t3 = FetchedThread("t3", "c@tldrnewsletter.com", "TLDR", "S3", None, "C" * 500, set())

    chunks = chunk_threads_by_chars([t1, t2, t3], max_batch_chars=800)
    assert len(chunks) == 3
    assert [c[0].thread_id for c in chunks] == ["t1", "t2", "t3"]


# ---------------------------------------------------------------------------
# 4. Full Pipeline Flow: Idempotency, DB Commit Before Gmail Mutation, Documents
# ---------------------------------------------------------------------------


class _FakeScalarResult:
    def __init__(self, items):
        self._items = items

    def all(self):
        return list(self._items)


class _FakeExecuteResult:
    def __init__(self, items=None, single=None):
        self._items = items or []
        self._single = single

    def scalars(self):
        return _FakeScalarResult(self._items)

    def scalar_one_or_none(self):
        return self._single


class _FakeAsyncSession:
    """In-memory mock AsyncSession recording commit ordering vs Gmail calls."""

    def __init__(self, *, event_log: List[str], existing_processed_ids: Sequence[str] = ()):
        self.event_log = event_log
        self.existing_processed_ids = set(existing_processed_ids)
        self.reports: Dict[date, DailyReport] = {}
        self.documents: List[Document] = []
        self.items: List[NewsletterItem] = []
        self.processed_threads: Dict[str, ProcessedThread] = {}
        self._next_id = 1

    def add(self, obj):
        if isinstance(obj, DailyReport):
            if obj.id is None:
                obj.id = self._next_id
                self._next_id += 1
            self.reports[obj.report_date] = obj
        elif isinstance(obj, Document):
            if obj.id is None:
                obj.id = self._next_id
                self._next_id += 1
            self.documents.append(obj)
        elif isinstance(obj, NewsletterItem):
            if obj.id is None:
                obj.id = self._next_id
                self._next_id += 1
            self.items.append(obj)
        elif isinstance(obj, ProcessedThread):
            self.processed_threads[obj.thread_id] = obj

    async def flush(self):
        pass

    async def commit(self):
        self.event_log.append("db_commit")

    async def execute(self, stmt):
        sql_str = str(stmt)
        if "FROM processed_threads" in sql_str:
            # Handle both IN query and single thread lookup
            if "IN" in sql_str:
                return _FakeExecuteResult(items=list(self.existing_processed_ids))
            # Return first matching processed thread for post-commit update
            for pt in self.processed_threads.values():
                if not pt.gmail_updated:
                    return _FakeExecuteResult(single=pt)
            return _FakeExecuteResult(single=None)
        if "FROM users" in sql_str:
            return _FakeExecuteResult(single="uid_eliran")
        if "FROM daily_reports" in sql_str:
            existing = next(iter(self.reports.values()), None)
            return _FakeExecuteResult(single=existing)
        return _FakeExecuteResult()


@pytest.mark.asyncio
async def test_pipeline_commits_db_before_mutating_gmail_and_creates_tagged_documents():
    event_log: List[str] = []

    fake_gmail = AsyncMock()
    fake_gmail.list_thread_ids.return_value = ["t_already_done", "t_new_1"]
    fake_gmail.fetch_thread.return_value = FetchedThread(
        thread_id="t_new_1",
        sender="TLDR <dan@tldrnewsletter.com>",
        newsletter_source="TLDR",
        subject="TLDR Daily",
        received_at=datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc),
        body_markdown="SpaceX caught booster [Engadget](https://www.engadget.com/starship-16)",
        extracted_urls={"https://www.engadget.com/starship-16"},
    )

    async def _record_gmail_modify(tid, label_id, label_name="Newsletters"):
        event_log.append(f"gmail_modify:{tid}:{label_id}:{label_name}")

    fake_gmail.archive_and_label_thread.side_effect = _record_gmail_modify

    async def _fake_summarizer(threads, report_date_str, tz_name):
        assert len(threads) == 1
        assert threads[0].thread_id == "t_new_1"
        return DailyNewsletterReportSchema(
            report_date=report_date_str,
            headline_summary="SpaceX caught the Starship Flight 16 booster.",
            items=[
                NewsletterItemSchema(
                    category="Tech",
                    title="SpaceX Starship Flight 16 Booster Catch",
                    summary="SpaceX caught the Super Heavy booster during Flight 16.",
                    sources=[
                        NewsletterSourceLink(
                            label="Engadget", url="https://www.engadget.com/starship-16"
                        )
                    ],
                    newsletter_sources=["TLDR"],
                    thread_ids=["t_new_1"],
                )
            ],
        )

    fake_db = _FakeAsyncSession(
        event_log=event_log,
        existing_processed_ids=["t_already_done"],
    )

    service = NewsletterPipelineService(
        gmail_client=fake_gmail,
        summarizer=_fake_summarizer,
    )

    result = await service.run(
        fake_db,
        user_id="uid_eliran",
        report_date_override=date(2026, 12, 22),
        dry_run=False,
        generate_embeddings=False,
    )

    assert result["status"] == "ok"
    assert result["threads_found"] == 2
    assert result["threads_processed"] == 1
    assert result["skipped"] == 1
    assert result["items_saved"] == 1
    assert result["documents_created"] == 1
    assert result["gmail_updated_count"] == 1

    # Critical safety invariant: DB commit MUST occur BEFORE Gmail mutation
    first_commit_idx = event_log.index("db_commit")
    gmail_idx = event_log.index("gmail_modify:t_new_1:Label_16:Newsletters")
    assert first_commit_idx < gmail_idx

    # Document created with Newsletter Smart Folder + TLDR & Tech tags
    assert len(fake_db.documents) == 1
    doc = fake_db.documents[0]
    assert doc.site_name == "Newsletter"
    assert doc.source_type == "newsletter"
    assert doc.content_type == "Tech"
    assert doc.authors == "TLDR"
    assert "TLDR" in doc.metadata_keywords
    assert "Tech" in doc.metadata_keywords
    assert doc.document_metadata["newsletter_sources"] == ["TLDR"]

    # NewsletterItem links back to Document
    assert len(fake_db.items) == 1
    assert fake_db.items[0].document_id == doc.id
    assert fake_db.items[0].newsletter_sources == ["TLDR"]

    # ProcessedThread marked gmail_updated=True after Gmail call
    assert fake_db.processed_threads["t_new_1"].gmail_updated is True


@pytest.mark.asyncio
async def test_resolve_owner_user_matches_gmail_profile_email(monkeypatch):
    from app.core import config as cfg_mod

    monkeypatch.setattr(cfg_mod.settings, "NEWSLETTER_USER_ID", None)
    monkeypatch.setattr(cfg_mod.settings, "DUMMY_USER", "777")

    fake_gmail = AsyncMock()
    fake_gmail.get_profile_email.return_value = "eboraks@gmail.com"

    captured_sql: List[str] = []

    class _EmailLookupSession:
        async def execute(self, stmt):
            sql = str(stmt)
            captured_sql.append(sql)
            if "lower(users.email)" in sql.lower():
                return _FakeExecuteResult(single="HqAXhad3jrUWmPibnMf1xZczNIq2")
            return _FakeExecuteResult(single=None)

    service = NewsletterPipelineService(gmail_client=fake_gmail)
    uid = await service._resolve_owner_user_id(_EmailLookupSession())
    assert uid == "HqAXhad3jrUWmPibnMf1xZczNIq2"
    fake_gmail.get_profile_email.assert_awaited_once()
    assert any("lower(users.email)" in s.lower() for s in captured_sql)


@pytest.mark.asyncio
async def test_verify_newsletter_job_caller_accepts_firebase_bearer_token(monkeypatch):
    from app.api.routes import newsletter as nl_route

    monkeypatch.setattr(nl_route, "_verify_google_oidc_token", AsyncMock(return_value=None))
    mock_verify = AsyncMock(
        return_value={"uid": "HqAXhad3jrUWmPibnMf1xZczNIq2", "email": "eboraks@gmail.com"}
    )
    monkeypatch.setattr(nl_route.firebase_auth, "verify_id_token", mock_verify)

    caller = await nl_route.verify_newsletter_job_caller(
        request=None,
        authorization="Bearer fake-firebase-id-token",
        x_newsletter_job_secret=None,
    )
    assert caller == {
        "auth_type": "firebase",
        "user_id": "HqAXhad3jrUWmPibnMf1xZczNIq2",
        "email": "eboraks@gmail.com",
    }
    mock_verify.assert_awaited_once_with("fake-firebase-id-token")


def test_gmail_client_isolates_http_service_per_thread(monkeypatch):
    import concurrent.futures
    import threading
    from unittest.mock import MagicMock

    import googleapiclient.discovery as discovery_mod
    from app.services.gmail_service import GmailClient

    client = GmailClient(client_id="cid", client_secret="csec", refresh_token="rtok")
    fake_creds = MagicMock(valid=True, expired=False)
    monkeypatch.setattr(client, "_get_credentials", lambda: fake_creds)

    created_services = []
    lock = threading.Lock()

    def _fake_build(api, version, *, http, cache_discovery):
        svc = MagicMock(name=f"svc-{id(http)}")
        svc._http_obj = http
        with lock:
            created_services.append((threading.get_ident(), svc, http))
        return svc

    monkeypatch.setattr(discovery_mod, "build", _fake_build)

    barrier = threading.Barrier(3)

    def _worker():
        barrier.wait()
        s1 = client._build_service()
        s2 = client._build_service()
        assert s1 is s2  # Reused within same thread
        return id(s1), id(s1._http_obj)

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        results = [f.result() for f in [pool.submit(_worker) for _ in range(3)]]

    service_ids = {r[0] for r in results}
    http_ids = {r[1] for r in results}
    assert len(service_ids) == 3
    assert len(http_ids) == 3

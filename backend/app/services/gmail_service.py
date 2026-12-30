"""
Gmail API client and URL-preserving email parser for the Daily Newsletter Pipeline.

- Loads approved senders, display tags, Gmail label, and limits from
  ``backend/agent/newsletter_config.yaml`` (auto-reloading on mtime change).
- Converts HTML newsletter emails to clean Markdown while preserving all
  hyperlinks (``[anchor](url)``) AND extracting every URL from both HTML
  ``<a href>`` attributes and plain-text bodies (including numbered link
  footers such as TLDR's ``[8] https://...``).
- Never logs OAuth secrets, refresh tokens, or full raw email bodies.
"""

from __future__ import annotations

import asyncio
import base64
import html as html_lib
import os
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import yaml
from bs4 import BeautifulSoup, NavigableString, Tag

from app.core.config import settings
from app.utils.logging import get_logger

logger = get_logger(__name__)

_NEWSLETTER_CONFIG_PATH = (
    Path(__file__).resolve().parent.parent.parent / "agent" / "newsletter_config.yaml"
)

GMAIL_MODIFY_SCOPE = "https://www.googleapis.com/auth/gmail.modify"

_URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+", re.IGNORECASE)

_cached_nl_config: Optional["NewsletterPipelineConfig"] = None
_cached_nl_mtime: Optional[float] = None


@dataclass(frozen=True)
class SenderRule:
    from_pattern: str
    label: str


@dataclass(frozen=True)
class NewsletterPipelineConfig:
    newsletters_label_name: str
    newsletters_label_id: str
    base_filter: str
    senders: Tuple[SenderRule, ...]
    timezone: str
    max_batch_chars: int
    max_chars_per_thread: int
    smart_folder_name: str
    generate_embeddings: bool
    run_kg_extraction: bool
    lookback_days: int = 2
    max_threads_per_run: int = 25

    def build_gmail_query(self, lookback_days_override: Optional[int] = None) -> str:
        """
        Build the Gmail search query from the configured Gmail label + base_filter + lookback window.
        No sender addresses are hardcoded in the query — any unread email carrying
        ``newsletters_label_name`` (via Gmail filter rules) is included.
        """
        effective_days = self.lookback_days if lookback_days_override is None else lookback_days_override
        parts: List[str] = []

        label_name = (self.newsletters_label_name or "").strip()
        if label_name and "label:" not in self.base_filter.lower():
            if any(ch.isspace() for ch in label_name):
                parts.append(f'label:"{label_name}"')
            else:
                parts.append(f"label:{label_name}")

        if self.base_filter:
            parts.append(self.base_filter)

        if effective_days and effective_days > 0 and "newer_than:" not in self.base_filter.lower():
            parts.append(f"newer_than:{effective_days}d")

        return " ".join(parts)

    def resolve_newsletter_label(self, from_header: str) -> str:
        """
        Map an email ``From:`` header to its human-readable newsletter source tag
        (e.g. ``"TLDR"``, ``"Latent Space"``, ``"Ask Haviv Anything"``).
        """
        raw = (from_header or "").strip()
        display_name, addr = parseaddr(raw)
        haystack = f"{display_name} {addr} {raw}".lower()

        for rule in self.senders:
            if rule.from_pattern.lower() in haystack:
                return rule.label

        # Fallback: clean display name or domain
        clean_name = display_name.strip().strip('"').strip("'")
        if clean_name:
            return clean_name[:60]
        if "@" in addr:
            domain = addr.split("@", 1)[1].lower()
            for prefix in ("mail.", "newsletter.", "news.", "www."):
                if domain.startswith(prefix):
                    domain = domain[len(prefix) :]
            return domain.split(".")[0].capitalize() or domain
        return "Newsletter"


def get_newsletter_config(config_path: Optional[Path] = None) -> NewsletterPipelineConfig:
    """Load and cache ``newsletter_config.yaml``, auto-reloading when modified on disk."""
    global _cached_nl_config, _cached_nl_mtime
    path = config_path or _NEWSLETTER_CONFIG_PATH
    mtime = path.stat().st_mtime

    if config_path is None and _cached_nl_config is not None and _cached_nl_mtime == mtime:
        return _cached_nl_config

    with open(path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    gmail_raw = raw.get("gmail") or {}
    pipeline_raw = raw.get("pipeline") or {}
    raw_sender_labels = raw.get("sender_labels")
    if raw_sender_labels is None:
        raw_sender_labels = raw.get("senders")
    senders = tuple(
        SenderRule(
            from_pattern=str(entry["from"]).strip(),
            label=str(entry.get("label") or entry["from"]).strip(),
        )
        for entry in (raw_sender_labels or [])
        if entry and entry.get("from")
    )

    label_name = (
        os.getenv("GMAIL_NEWSLETTERS_LABEL_NAME")
        or str(gmail_raw.get("newsletters_label_name", "Newsletters"))
    ).strip() or "Newsletters"
    label_id = os.getenv("GMAIL_NEWSLETTERS_LABEL_ID") or str(
        gmail_raw.get("newsletters_label_id", settings.GMAIL_NEWSLETTERS_LABEL_ID or "Label_16")
    )
    tz = os.getenv("REPORT_TIMEZONE") or str(
        pipeline_raw.get("timezone", settings.REPORT_TIMEZONE or "America/New_York")
    )

    parsed = NewsletterPipelineConfig(
        newsletters_label_name=label_name,
        newsletters_label_id=label_id,
        base_filter=str(gmail_raw.get("base_filter", "is:unread")).strip(),
        senders=senders,
        timezone=tz,
        max_batch_chars=int(pipeline_raw.get("max_batch_chars", 180000)),
        max_chars_per_thread=int(pipeline_raw.get("max_chars_per_thread", 45000)),
        smart_folder_name=str(pipeline_raw.get("smart_folder_name", "Newsletter")).strip() or "Newsletter",
        generate_embeddings=bool(pipeline_raw.get("generate_embeddings", True)),
        run_kg_extraction=bool(pipeline_raw.get("run_kg_extraction", False)),
        lookback_days=int(gmail_raw.get("lookback_days", 2)),
        max_threads_per_run=int(gmail_raw.get("max_threads_per_run", 25)),
    )

    if config_path is None:
        _cached_nl_config = parsed
        _cached_nl_mtime = mtime
    return parsed


@dataclass
class FetchedThread:
    thread_id: str
    sender: str
    newsletter_source: str
    subject: str
    received_at: Optional[datetime]
    body_markdown: str
    extracted_urls: Set[str] = field(default_factory=set)

    @property
    def date_utc_iso(self) -> str:
        if self.received_at is None:
            return ""
        dt = self.received_at
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# HTML / Plain-text URL-preserving parsing helpers
# ---------------------------------------------------------------------------


def _clean_url(raw_url: str) -> Optional[str]:
    """Normalize and validate an HTTP(S) URL, stripping trailing sentence punctuation."""
    if not raw_url:
        return None
    u = html_lib.unescape(raw_url).strip()
    if not (u.startswith("http://") or u.startswith("https://")):
        return None
    # Trim trailing punctuation that commonly hugs URLs in prose
    while u and u[-1] in ".,;:!?'\"":
        u = u[:-1]
    # Balance stray closing parens/brackets
    while u.endswith(")") and u.count(")") > u.count("("):
        u = u[:-1]
    while u.endswith("]") and u.count("]") > u.count("["):
        u = u[:-1]
    return u if len(u) > 10 else None


def extract_urls_from_text(text: str) -> Set[str]:
    """Extract all HTTP(S) URLs from plain text (including TLDR numbered footers)."""
    urls: Set[str] = set()
    if not text:
        return urls
    for m in _URL_RE.findall(text):
        cleaned = _clean_url(m)
        if cleaned:
            urls.add(cleaned)
    return urls


def html_to_markdown_with_urls(raw_html: str) -> Tuple[str, Set[str]]:
    """
    Convert an HTML email body into clean Markdown while preserving hyperlinks
    as ``[anchor text](https://...)`` and returning the complete set of extracted
    HTTP(S) URLs.
    """
    if not raw_html:
        return "", set()

    soup = BeautifulSoup(raw_html, "html.parser")
    extracted_urls: Set[str] = set()

    # Remove non-content elements
    for tag in soup(["script", "style", "head", "noscript", "title", "meta", "link", "svg"]):
        tag.decompose()

    # Drop hidden preheader elements
    for el in list(soup.find_all(style=True)):
        style = (el.get("style") or "").lower().replace(" ", "")
        if "display:none" in style or "visibility:hidden" in style:
            el.decompose()

    # Replace <a> tags with Markdown links and record URLs
    for a in list(soup.find_all("a")):
        href = _clean_url(a.get("href") or "")
        anchor_text = " ".join(a.get_text(" ", strip=True).split())
        if href:
            extracted_urls.add(href)
            if anchor_text and anchor_text != href:
                a.replace_with(NavigableString(f"[{anchor_text}]({href})"))
            else:
                a.replace_with(NavigableString(href))
        else:
            a.replace_with(NavigableString(anchor_text))

    # Preserve simple structural formatting (headings, list items, line breaks)
    for br in soup.find_all("br"):
        br.replace_with(NavigableString("\n"))

    for h in soup.find_all(["h1", "h2", "h3", "h4"]):
        txt = " ".join(h.get_text(" ", strip=True).split())
        if txt:
            level = int(h.name[1])
            h.replace_with(NavigableString(f"\n\n{'#' * level} {txt}\n\n"))

    for li in soup.find_all("li"):
        txt = " ".join(li.get_text(" ", strip=True).split())
        if txt:
            li.replace_with(NavigableString(f"\n- {txt}"))

    for block in soup.find_all(["p", "div", "tr", "section", "article"]):
        if isinstance(block, Tag):
            block.append(NavigableString("\n"))

    text = soup.get_text()
    # Also harvest any bare URLs that appeared as text inside the HTML
    extracted_urls.update(extract_urls_from_text(text))

    # Clean whitespace while keeping paragraph breaks
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    cleaned_lines: List[str] = []
    blank_run = 0
    for line in lines:
        if not line:
            blank_run += 1
            if blank_run <= 1:
                cleaned_lines.append("")
        else:
            blank_run = 0
            cleaned_lines.append(line)

    markdown = "\n".join(cleaned_lines).strip()
    return markdown, extracted_urls


def _decode_b64url(data: Optional[str]) -> str:
    if not data:
        return ""
    padded = data + "=" * (-len(data) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", errors="replace")
    except Exception:
        return ""


def _walk_mime_parts(payload: Dict[str, Any], html_parts: List[str], plain_parts: List[str]) -> None:
    """Recursively collect text/html and text/plain MIME bodies from a Gmail message payload."""
    if not payload:
        return
    mime_type = (payload.get("mimeType") or "").lower()
    body_data = (payload.get("body") or {}).get("data")

    if mime_type == "text/html" and body_data:
        html_parts.append(_decode_b64url(body_data))
    elif mime_type == "text/plain" and body_data:
        plain_parts.append(_decode_b64url(body_data))

    for part in payload.get("parts") or []:
        _walk_mime_parts(part, html_parts, plain_parts)


def parse_gmail_thread(
    raw_thread: Dict[str, Any],
    cfg: Optional[NewsletterPipelineConfig] = None,
) -> FetchedThread:
    """
    Parse a raw Gmail API ``users.threads.get(format='full')`` payload into a
    ``FetchedThread`` with clean Markdown body, preserved URLs, and newsletter source tag.
    """
    nl_cfg = cfg or get_newsletter_config()
    thread_id = str(raw_thread.get("id") or "")
    messages = raw_thread.get("messages") or []

    sender = ""
    subject = ""
    received_at: Optional[datetime] = None

    body_chunks: List[str] = []
    all_urls: Set[str] = set()

    for msg in messages:
        payload = msg.get("payload") or {}
        headers = {
            (h.get("name") or "").lower(): (h.get("value") or "")
            for h in (payload.get("headers") or [])
        }
        if not sender and headers.get("from"):
            sender = headers["from"]
        if not subject and headers.get("subject"):
            subject = headers["subject"]
        if received_at is None and headers.get("date"):
            try:
                dt = parsedate_to_datetime(headers["date"])
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                received_at = dt
            except Exception:
                pass
        if received_at is None and msg.get("internalDate"):
            try:
                ms = int(msg["internalDate"])
                received_at = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
            except Exception:
                pass

        html_parts: List[str] = []
        plain_parts: List[str] = []
        _walk_mime_parts(payload, html_parts, plain_parts)

        plain_joined = "\n\n".join(p.strip() for p in plain_parts if p and p.strip())
        plain_urls = extract_urls_from_text(plain_joined)
        all_urls.update(plain_urls)

        if html_parts:
            html_joined = "\n".join(html_parts)
            md_text, html_urls = html_to_markdown_with_urls(html_joined)
            all_urls.update(html_urls)
            if md_text:
                body_chunks.append(md_text)
            elif plain_joined:
                body_chunks.append(plain_joined)
            # If plain text contains extra URLs not present in HTML (e.g. numbered link footer),
            # append them briefly so Gemini can cite them verbatim.
            extra_plain_urls = sorted(plain_urls - html_urls)
            if extra_plain_urls:
                body_chunks.append(
                    "Additional reference URLs from plain-text footer:\n"
                    + "\n".join(f"- {u}" for u in extra_plain_urls)
                )
        elif plain_joined:
            body_chunks.append(plain_joined)

    combined_body = "\n\n---\n\n".join(body_chunks).strip()
    if len(combined_body) > nl_cfg.max_chars_per_thread:
        combined_body = (
            combined_body[: nl_cfg.max_chars_per_thread] + "\n\n[... email truncated ...]"
        )

    newsletter_source = nl_cfg.resolve_newsletter_label(sender)

    return FetchedThread(
        thread_id=thread_id,
        sender=sender,
        newsletter_source=newsletter_source,
        subject=subject or "(no subject)",
        received_at=received_at,
        body_markdown=combined_body,
        extracted_urls=all_urls,
    )


# ---------------------------------------------------------------------------
# Gmail API Client
# ---------------------------------------------------------------------------


class GmailClient:
    """
    Async-friendly, thread-safe wrapper around the Gmail REST API (OAuth 2.0 refresh token).

    ``google-api-python-client`` uses ``httplib2``, which is NOT thread-safe and causes
    OpenSSL ``SSLError`` / segfaults when a single service object is shared across
    ``asyncio.to_thread`` workers. We therefore share the refreshed ``Credentials`` under a
    lock and maintain an isolated ``httplib2.Http`` + Gmail service per worker thread via
    ``threading.local()``.
    """

    def __init__(
        self,
        *,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        refresh_token: Optional[str] = None,
    ):
        self._client_id = client_id or settings.GMAIL_CLIENT_ID
        self._client_secret = client_secret or settings.GMAIL_CLIENT_SECRET
        self._refresh_token = refresh_token or settings.GMAIL_REFRESH_TOKEN
        self._creds = None
        self._creds_lock = threading.Lock()
        self._thread_local = threading.local()
        self._resolved_label_cache: Dict[str, str] = {}
        self._label_lock = threading.Lock()
        self._profile_email: Optional[str] = None

    def _get_credentials(self):
        with self._creds_lock:
            if self._creds is not None and self._creds.valid and not self._creds.expired:
                return self._creds

            missing = [
                name
                for name, val in (
                    ("GMAIL_CLIENT_ID", self._client_id),
                    ("GMAIL_CLIENT_SECRET", self._client_secret),
                    ("GMAIL_REFRESH_TOKEN", self._refresh_token),
                )
                if not val
            ]
            if missing:
                raise RuntimeError(
                    f"Gmail OAuth credentials missing: {', '.join(missing)}. "
                    "Configure them in environment variables / Secret Manager."
                )

            from google.auth.transport.requests import Request
            from google.oauth2.credentials import Credentials

            if self._creds is None:
                self._creds = Credentials(
                    token=None,
                    refresh_token=self._refresh_token,
                    token_uri="https://oauth2.googleapis.com/token",
                    client_id=self._client_id,
                    client_secret=self._client_secret,
                    scopes=[GMAIL_MODIFY_SCOPE],
                )
            self._creds.refresh(Request())
            return self._creds

    def _build_service(self):
        service = getattr(self._thread_local, "service", None)
        if service is not None:
            # Ensure shared credentials haven't expired
            self._get_credentials()
            return service

        import google_auth_httplib2
        import httplib2
        from googleapiclient.discovery import build

        creds = self._get_credentials()
        authed_http = google_auth_httplib2.AuthorizedHttp(
            creds, http=httplib2.Http(timeout=30)
        )
        service = build("gmail", "v1", http=authed_http, cache_discovery=False)
        self._thread_local.service = service
        return service

    def _list_thread_ids_sync(self, query: str) -> List[str]:
        service = self._build_service()
        thread_ids: List[str] = []
        page_token: Optional[str] = None

        while True:
            kwargs: Dict[str, Any] = {"userId": "me", "q": query, "maxResults": 100}
            if page_token:
                kwargs["pageToken"] = page_token
            resp = service.users().threads().list(**kwargs).execute(num_retries=3)
            for item in resp.get("threads") or []:
                tid = item.get("id")
                if tid:
                    thread_ids.append(str(tid))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break

        return thread_ids

    def _get_thread_sync(self, thread_id: str) -> Dict[str, Any]:
        service = self._build_service()
        return (
            service.users()
            .threads()
            .get(userId="me", id=thread_id, format="full")
            .execute(num_retries=3)
        )

    def _resolve_or_create_label_id_sync(self, label_id: str, fallback_name: str = "Newsletters") -> str:
        """
        Verify ``label_id`` exists in Gmail; if not, match by ``fallback_name``
        (case-insensitive) or create the label automatically so archiving never
        fails with HTTP 400 Invalid label.
        """
        with self._label_lock:
            if label_id in self._resolved_label_cache:
                return self._resolved_label_cache[label_id]

        service = self._build_service()
        labels = (
            service.users().labels().list(userId="me").execute(num_retries=3)
        ).get("labels") or []

        for lbl in labels:
            if lbl.get("id") == label_id:
                with self._label_lock:
                    self._resolved_label_cache[label_id] = label_id
                return label_id

        target_name = label_id if not label_id.startswith("Label_") else fallback_name
        for lbl in labels:
            if (lbl.get("name") or "").strip().lower() == target_name.lower():
                found_id = str(lbl["id"])
                logger.info("Resolved Gmail label %r -> %s", target_name, found_id)
                with self._label_lock:
                    self._resolved_label_cache[label_id] = found_id
                return found_id

        created = (
            service.users()
            .labels()
            .create(
                userId="me",
                body={
                    "name": target_name,
                    "labelListVisibility": "labelShow",
                    "messageListVisibility": "show",
                },
            )
            .execute(num_retries=3)
        )
        created_id = str(created["id"])
        logger.info("Created missing Gmail label %r -> %s", target_name, created_id)
        with self._label_lock:
            self._resolved_label_cache[label_id] = created_id
        return created_id

    def _modify_thread_sync(
        self, thread_id: str, label_id: str, label_name: str = "Newsletters"
    ) -> None:
        service = self._build_service()
        effective_label_id = self._resolve_or_create_label_id_sync(
            label_id, fallback_name=label_name
        )
        service.users().threads().modify(
            userId="me",
            id=thread_id,
            body={
                "addLabelIds": [effective_label_id],
                "removeLabelIds": ["UNREAD", "INBOX"],
            },
        ).execute(num_retries=3)

    def _get_profile_email_sync(self) -> Optional[str]:
        if self._profile_email is not None:
            return self._profile_email
        service = self._build_service()
        profile = service.users().getProfile(userId="me").execute(num_retries=3)
        email_addr = (profile.get("emailAddress") or "").strip()
        self._profile_email = email_addr or None
        return self._profile_email

    async def get_profile_email(self) -> Optional[str]:
        return await asyncio.to_thread(self._get_profile_email_sync)

    async def list_thread_ids(self, query: str) -> List[str]:
        return await asyncio.to_thread(self._list_thread_ids_sync, query)

    async def fetch_thread(
        self,
        thread_id: str,
        cfg: Optional[NewsletterPipelineConfig] = None,
    ) -> FetchedThread:
        raw = await asyncio.to_thread(self._get_thread_sync, thread_id)
        return parse_gmail_thread(raw, cfg=cfg)

    async def archive_and_label_thread(
        self, thread_id: str, label_id: str, label_name: str = "Newsletters"
    ) -> None:
        await asyncio.to_thread(self._modify_thread_sync, thread_id, label_id, label_name)

"""
PDF content extraction. Sibling to html_content_service — same input shape
(raw bytes/string, source URL) and same output shape (ContentExtraction)
so downstream code (document_service, kg_pipeline, dspy_content_service,
embedding_service) is unchanged.

Uses pymupdf4llm to produce LLM-friendly markdown that preserves heading
hierarchy and basic table structure. Page chunks are concatenated with
explicit `## Page N` markers so the markdown chunker (RecursiveCharacter
TextSplitter) has natural break points.

Scope intentionally NOT covered in v1:
- OCR for image-only/scanned PDFs (extraction returns empty content; we set
  extraction_confidence=0.0 and the upstream pipeline skips analysis).
- Image/figure extraction.
- Direct file uploads (only URL-fetched PDFs are supported today).
"""

from typing import Optional
from urllib.parse import urlparse, unquote

import pymupdf
import pymupdf4llm

from app.models import ContentExtraction
from app.utils.logging import get_logger

logger = get_logger(__name__)


def _title_from_url(url: str) -> str:
    """Last URL path segment, sans extension, decoded — useful as a title fallback."""
    if not url:
        return ""
    try:
        path = urlparse(url).path or ""
        name = unquote(path.rsplit("/", 1)[-1])
        if name.lower().endswith(".pdf"):
            name = name[:-4]
        return name.replace("_", " ").replace("-", " ").strip()
    except Exception:
        return ""


def _sanitize_title(raw: str) -> str:
    """
    PDFs frequently have junk titles in metadata: 'Microsoft Word - paper.doc',
    'untitled', the full file path, etc. Reject obvious garbage so the URL
    filename fallback wins for those.
    """
    t = (raw or "").strip()
    if not t:
        return ""
    low = t.lower()
    bad_markers = (
        "microsoft word",
        "untitled",
        "document1",
        ".doc", ".docx", ".tex", ".pdf",
    )
    if any(m in low for m in bad_markers):
        return ""
    return t


class PdfContentService:
    """Extract markdown content + metadata from PDF bytes."""

    async def extract_content(self, pdf_bytes: bytes, url: str = "") -> ContentExtraction:
        """
        Extract structured content from a PDF.

        Args:
            pdf_bytes: Raw PDF bytes (as returned by web_fetcher.fetch_page with accept_pdf=True).
            url: Source URL — used for the title-fallback chain.

        Returns a ContentExtraction with:
            - content: markdown, page-chunked with `## Page N\\n\\n---\\n\\n` separators.
            - title: PDF metadata > URL filename > "Untitled PDF".
            - author: PDF metadata if present.
            - metadata: {"page_count": int, "source_format": "pdf"}.
            - extraction_confidence: 1.0 if any text extracted, 0.0 if empty (scanned PDFs).
        """
        if not pdf_bytes:
            return _empty(extraction_notes="No PDF bytes received")

        try:
            # Open from bytes; this is sync but fast (no LLM calls happen here).
            doc = pymupdf.Document(stream=pdf_bytes, filetype="pdf")
        except Exception as e:
            logger.error(f"Failed to open PDF: {e}", exc_info=True)
            return _empty(extraction_notes=f"PDF open failed: {e}")

        try:
            pdf_meta = doc.metadata or {}
            page_count = doc.page_count
            pdf_title = _sanitize_title(pdf_meta.get("title", ""))
            pdf_author = (pdf_meta.get("author") or "").strip()

            try:
                page_chunks = pymupdf4llm.to_markdown(
                    doc=doc,
                    page_chunks=True,
                    show_progress=False,
                    ignore_images=True,
                    ignore_graphics=True,
                )
            except Exception as e:
                logger.error(f"pymupdf4llm.to_markdown failed: {e}", exc_info=True)
                return _empty(
                    extraction_notes=f"PDF text extraction failed: {e}",
                    metadata={"page_count": page_count, "source_format": "pdf"},
                )

            # Stitch pages into a single markdown string with explicit page markers.
            # The markers double as natural break points for downstream chunking.
            parts = []
            for chunk in page_chunks or []:
                text = (chunk.get("text") or "").strip()
                if not text:
                    continue
                page_meta = chunk.get("metadata") or {}
                page_num = page_meta.get("page", "?")
                parts.append(f"## Page {page_num}\n\n{text}")
            markdown = "\n\n---\n\n".join(parts).strip()

            if not markdown:
                # Likely a scanned/image-only PDF. Don't crash — let the upstream
                # pipeline treat it as "no content" and surface a clean error.
                logger.warning(f"PDF extraction produced no text (likely scanned/image-only): {url}")
                return _empty(
                    extraction_notes=f"No text extracted — likely scanned/image-only PDF ({page_count} pages)",
                    metadata={"page_count": page_count, "source_format": "pdf"},
                )

            title = pdf_title or _title_from_url(url) or "Untitled PDF"

            logger.info(
                f"PDF extracted: {page_count} pages, "
                f"{len(markdown)} chars of markdown, title={title!r}"
            )

            return ContentExtraction(
                page_type="pdf",
                title=title,
                content=markdown,
                author=pdf_author,
                publication_date="",
                tags=[],
                metadata={
                    "page_count": page_count,
                    "source_format": "pdf",
                    "pdf_metadata": {
                        k: v for k, v in pdf_meta.items()
                        if k in {"title", "author", "subject", "keywords", "creator", "producer"}
                        and v
                    },
                },
                extraction_confidence=1.0,
                extraction_notes=f"pymupdf4llm extraction; {page_count} pages",
                image_url="",
            )
        finally:
            try:
                doc.close()
            except Exception:
                pass


def _empty(
    extraction_notes: str = "",
    metadata: Optional[dict] = None,
) -> ContentExtraction:
    return ContentExtraction(
        page_type="pdf",
        title="",
        content="",
        author="",
        publication_date="",
        tags=[],
        metadata=metadata or {"source_format": "pdf"},
        extraction_confidence=0.0,
        extraction_notes=extraction_notes,
        image_url="",
    )

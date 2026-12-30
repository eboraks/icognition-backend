"""Unit tests for document read state tracking (`Document.opened_at` + POST /documents/{id}/read)."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.api.models.document_models import DocumentResponse
from app.api.routes.documents import mark_document_read
from app.models import Document


@pytest.mark.asyncio
async def test_mark_document_read_sets_and_clears_opened_at():
    doc = Document(
        id=401,
        user_id="uid_test",
        title="Test Article",
        url="https://example.com/a",
        content_source="newsletter",
        updated_at=datetime.now(timezone.utc),
        opened_at=None,
    )

    fake_session = MagicMock()
    fake_session.add = MagicMock()
    fake_session.commit = AsyncMock()
    fake_session.refresh = AsyncMock()

    user_ctx = SimpleNamespace(user_id="uid_test", is_authenticated=True, email="test@example.com")

    with patch("app.api.routes.documents.DocumentService") as mock_svc_cls:
        mock_svc = mock_svc_cls.return_value
        mock_svc.get_document_by_id = AsyncMock(return_value=doc)

        # 1. Mark read sets opened_at
        resp1 = await mark_document_read(
            document_id=401, is_read=True, user_context=user_ctx, session=fake_session
        )
        assert isinstance(resp1, DocumentResponse)
        assert resp1.opened_at is not None
        first_opened = resp1.opened_at

        # 2. Marking read again preserves original opened_at timestamp
        resp2 = await mark_document_read(
            document_id=401, is_read=True, user_context=user_ctx, session=fake_session
        )
        assert resp2.opened_at == first_opened

        # 3. Mark unread clears opened_at back to None
        resp3 = await mark_document_read(
            document_id=401, is_read=False, user_context=user_ctx, session=fake_session
        )
        assert resp3.opened_at is None

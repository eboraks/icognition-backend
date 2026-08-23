"""
Web search endpoint backed by Tavily.

Used by the iOS in-app browser's address bar so the user can type a query (not
just a URL) and get clean, ad-free ranked results — no Google page, no ads,
and no embedded-webview restrictions.
"""
import asyncio
from typing import List

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel

from app.core.user_context import UserContext, get_authenticated_user_context
from app.chat_workflows.tavily_tools import _get_client, _domain_of
from app.utils.logging import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1/search", tags=["search"])


class WebSearchResult(BaseModel):
    title: str
    url: str
    content: str
    domain: str


class WebSearchResponse(BaseModel):
    query: str
    results: List[WebSearchResult]


@router.get("/web", response_model=WebSearchResponse)
async def web_search(
    query: str = Query(..., min_length=1, description="Search query"),
    topic: str = Query("general", description="'general' or 'news'"),
    user_context: UserContext = Depends(get_authenticated_user_context),
):
    """Search the web via Tavily and return ranked results (title/url/snippet)."""
    client = _get_client()
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Search is not configured (TAVILY_API_KEY missing)",
        )

    def _search():
        return client.search(
            query=query,
            search_depth="basic",   # fast — this powers an interactive address bar
            topic=topic if topic in ("general", "news") else "general",
            max_results=8,
            include_answer=False,
        )

    try:
        response = await asyncio.to_thread(_search)
    except Exception as e:
        logger.error(f"Tavily web search failed for '{query}': {e}")
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Search failed")

    results: List[WebSearchResult] = []
    for r in (response.get("results") or []):
        url = (r.get("url") or "").strip()
        if not url:
            continue
        results.append(
            WebSearchResult(
                title=(r.get("title") or "Untitled").strip(),
                url=url,
                content=(r.get("content") or "")[:300],
                domain=_domain_of(url),
            )
        )

    return WebSearchResponse(query=query, results=results)

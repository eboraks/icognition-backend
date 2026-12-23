"""
Research sub-agent backed by LangChain's ``create_agent``.

Each sub-agent runs in parallel as part of the research multi-agent workflow.
It uses Tavily for search and extract, saves worthwhile findings as Document
rows linked to the parent ResearchSession, and uses ``ToolCallLimitMiddleware``
+ retry middleware rather than a hand-rolled tool loop.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List

from langchain.agents import create_agent
from langchain.agents.middleware import (
    ModelRetryMiddleware,
    ToolCallLimitMiddleware,
    ToolRetryMiddleware,
)
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from sqlalchemy.ext.asyncio import AsyncSession

from app.chat_workflows.tavily_tools import get_tavily_extract_tool, get_tavily_search_tool
from app.services.agent_config_service import build_chat_model
from app.services.document_service import DocumentService
from app.services.prompt_service import get_prompt
from app.services.prompt_utils import PromptType
from app.utils.langfuse_worker import get_langfuse_handler
from app.utils.logging import get_logger

logger = get_logger(__name__)

MAX_DOCS_PER_SUBAGENT = 3


def _extract_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if str(item.get("type", "")).lower() in ("thinking", "reasoning", "thought"):
                    continue
                if item.get("text"):
                    parts.append(str(item["text"]))
        return "".join(parts)
    return str(content)


def _make_save_research_document_tool(
    db_session: AsyncSession,
    user_id: str,
    research_session_id: int,
    saved_doc_ids: List[int],
):
    """Build a ``save_research_document`` tool closed over this sub-agent's state."""

    @tool
    async def save_research_document(url: str, title: str = "") -> str:
        """
        Save a worthwhile research finding as a permanent Document in the user's library.
        The document will be linked to the current research session and processed by
        the existing KG extraction and theme assignment pipelines.

        Args:
            url: The URL of the source to save.
            title: Optional title hint (will be overridden by extraction if present).

        Returns:
            Confirmation with document ID, or error message.
        """
        if len(saved_doc_ids) >= MAX_DOCS_PER_SUBAGENT:
            return f"Document save limit reached ({MAX_DOCS_PER_SUBAGENT} per sub-agent)"

        try:
            doc_service = DocumentService(db_session)
            document = await doc_service.create_document_from_url(
                user_id=user_id,
                url=url,
                title=title or None,
            )

            if not document.content or not document.content.strip():
                meta = document.document_metadata or {}
                fetch_error = (
                    meta.get("fetch_error")
                    or (meta.get("fetch_metadata") or {}).get("error")
                    or "no content extracted"
                )
                doc_id_for_log = document.id
                await db_session.delete(document)
                await db_session.commit()
                logger.info(
                    "Sub-agent discarded research doc %s for %s: %s",
                    doc_id_for_log,
                    url,
                    fetch_error,
                )
                return f"Skipped {url}: fetch failed ({fetch_error})"

            if document.raw_html:
                document.raw_html = document.raw_html.replace("\x00", "")

            document.research_session_id = research_session_id
            await db_session.commit()
            await db_session.refresh(document)

            saved_doc_ids.append(document.id)
            logger.info(
                "Sub-agent saved document %s for research_session=%s",
                document.id,
                research_session_id,
            )

            from datetime import datetime
            from sqlalchemy import select
            from app.db.database import async_session as get_async_session
            from app.models import Document
            from app.services.dspy_content_service import get_dspy_content_service
            from app.services.embedding_service import get_embedding_service
            from app.services.kg_pipeline import process_document_kg_background

            async def _process_research_doc(doc_id, uid):
                try:
                    async with get_async_session() as sess:
                        fresh = await sess.execute(
                            select(Document).where(Document.id == doc_id)
                        )
                        doc = fresh.scalar_one_or_none()
                        if doc is None:
                            logger.warning("Research doc %s vanished before post-processing", doc_id)
                            return

                        if doc.content and doc.content.strip():
                            try:
                                dspy_svc = get_dspy_content_service()
                                analysis = await dspy_svc.analyze_document_content(
                                    content=doc.content,
                                    title=doc.title,
                                    url=doc.url,
                                )
                                doc.ai_is_about = analysis["summary"]
                                doc.ai_markdown_content = analysis.get("markdown_content", "")
                                doc.extracted_content = analysis["extracted_content"]
                                doc.source_type = analysis["extracted_content"]["source_type"]
                                doc.updated_at = datetime.now()
                            except Exception as e:
                                logger.error("DSPy analysis failed for research doc %s: %s", doc_id, e)

                        emb_svc = get_embedding_service()
                        await emb_svc.generate_and_store_document_embeddings(
                            session=sess, document=doc, user_id=uid
                        )
                        await sess.commit()

                    await process_document_kg_background(doc_id, uid)
                except Exception as e:
                    logger.error("Background processing for research doc %s: %s", doc_id, e)

            asyncio.create_task(_process_research_doc(document.id, user_id))

            return f"Saved document {document.id}: {document.title}"
        except Exception as e:
            logger.error("save_research_document failed for %s: %s", url, e)
            try:
                await db_session.rollback()
            except Exception:
                pass
            return f"Error saving document: {str(e)}"

    return save_research_document


async def run_subagent(
    sub_topic: str,
    brief: str,
    user_id: str,
    db_session: AsyncSession,
    research_session_id: int,
    max_tool_calls: int = 4,
) -> Dict[str, Any]:
    """
    Run a research sub-agent for a single sub-topic using ``create_agent``
    with ``ToolCallLimitMiddleware`` and retry middleware.
    """
    saved_doc_ids: List[int] = []
    extracted_contents: List[Dict[str, str]] = []

    search_tool = get_tavily_search_tool()
    extract_tool = get_tavily_extract_tool()
    save_tool = _make_save_research_document_tool(
        db_session, user_id, research_session_id, saved_doc_ids
    )

    if search_tool is None or extract_tool is None:
        logger.error("Tavily tools not available — sub-agent cannot run")
        return {
            "sub_topic": sub_topic,
            "saved_doc_ids": [],
            "findings_summary": "Tavily API not configured.",
            "extracted_contents": [],
            "tool_calls_used": 0,
        }

    # Wrap tavily_extract so extracted content is captured for the final writer
    @tool
    async def tavily_extract(url: str) -> str:
        """Extract clean markdown content from a single URL using Tavily."""
        result = await extract_tool.ainvoke({"url": url})
        result_str = str(result or "")
        if result_str and not result_str.startswith("Error"):
            extracted_contents.append({"url": url, "content": result_str[:2000]})
        return result_str

    lf_handler = get_langfuse_handler()
    callbacks = [lf_handler] if lf_handler else None

    llm, _, _ = build_chat_model(
        role="research_subagent",
        temperature=0.2,
        callbacks=callbacks,
    )

    prompt_obj = get_prompt(PromptType.CHAT_RESEARCH_SUBAGENT.value)
    if not prompt_obj or not prompt_obj.system_prompt:
        raise ValueError(
            f"Missing prompt: {PromptType.CHAT_RESEARCH_SUBAGENT.value}. "
            "Add it to backend/agent/prompts/research.yaml"
        )
    system_text = prompt_obj.system_prompt.format(
        sub_topic=sub_topic, brief=brief, max_tool_calls=max_tool_calls
    )

    subagent = create_agent(
        model=llm,
        tools=[search_tool, tavily_extract, save_tool],
        system_prompt=system_text,
        middleware=[
            ModelRetryMiddleware(max_retries=2, backoff_factor=2.0, initial_delay=1.0),
            ToolRetryMiddleware(max_retries=2, backoff_factor=2.0, initial_delay=1.0),
            ToolCallLimitMiddleware(run_limit=max_tool_calls, exit_behavior="continue"),
        ],
        name="icognition_research_subagent",
    )

    findings_summary = ""
    tool_calls_used = 0
    try:
        result = await subagent.ainvoke(
            {"messages": [HumanMessage(content=f"Research the sub-topic: {sub_topic}")]},
            config={"callbacks": callbacks} if callbacks else None,
        )
        out_messages = result.get("messages") or []
        tool_calls_used = sum(1 for m in out_messages if isinstance(m, ToolMessage))
        for m in reversed(out_messages):
            if isinstance(m, AIMessage) and not getattr(m, "tool_calls", None):
                findings_summary = _extract_text(m.content).strip()
                if findings_summary:
                    break
    except Exception as e:
        logger.error("Sub-agent execution failed for '%s': %s", sub_topic, e, exc_info=True)
        findings_summary = f"Sub-agent encountered errors: {e}"

    if not findings_summary:
        findings_summary = "No findings summarized."

    logger.info(
        "Sub-agent for '%s' complete: %d docs saved, %d tool calls used",
        sub_topic,
        len(saved_doc_ids),
        tool_calls_used,
    )

    return {
        "sub_topic": sub_topic,
        "saved_doc_ids": saved_doc_ids,
        "findings_summary": findings_summary,
        "extracted_contents": extracted_contents,
        "tool_calls_used": tool_calls_used,
    }

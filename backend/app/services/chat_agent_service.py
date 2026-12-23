"""
Chat agent service backed by LangChain's ``create_agent``, YAML-driven
configuration (``backend/agent/agent_config.yaml``), and PostgreSQL short-term
(``AsyncPostgresSaver``) + long-term (``AsyncPostgresStore``) memory.
"""

from __future__ import annotations

import re
import uuid
from typing import Any, Dict, List, Optional

from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.store.postgres.aio import AsyncPostgresStore
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from sqlalchemy import select
from tenacity import RetryError

from app.chat_workflows.chat_agent import build_chat_agent
from app.chat_workflows.tools import (
    create_knowledge_graph_tool,
    create_retrieve_documents_tool,
    strip_html_and_clean,
)
from app.db.database import async_session, get_database_url, is_remote_host
from app.services.agent_config_service import build_chat_model, get_agent_config
from app.services.chat_session_service import ChatSessionService
from app.services.document_service import DocumentService
from app.services.prompt_service import get_all_skills, get_default_skill, get_prompt
from app.services.prompt_utils import PromptType
from app.utils.langfuse_worker import get_langfuse_handler
from app.utils.langsmith_tracing import enable_langsmith_tracing
from app.utils.logging import get_logger

logger = get_logger(__name__)

# Tool name → friendly SSE status message
_TOOL_STATUS_MESSAGES = {
    "retrieve_documents_tool": "Searching your saved library...",
    "tavily_search": "Searching the web...",
    "tavily_extract": "Reading web source...",
    "fetch_social_post_tool": "Fetching post content...",
    "knowledge_graph_tool": "Checking your knowledge graph...",
    "remember_user_fact": "Saving to memory...",
    "search_user_memories": "Checking saved memories...",
}


def _normalize_content(content: Any) -> str:
    """
    Flatten Gemini's string or list-of-blocks content into plain answer text.
    Explicitly ignores internal thinking/reasoning blocks so thought tokens
    never leak into the user-visible response.
    """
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
                block_type = str(item.get("type", "")).lower()
                if block_type in ("thinking", "reasoning", "thought"):
                    continue
                text_val = item.get("text")
                if text_val:
                    parts.append(str(text_val))
            else:
                text_attr = getattr(item, "text", None)
                if text_attr:
                    parts.append(str(text_attr))
        return "".join(parts)
    return str(content)


def extract_text_from_content(content: Any) -> str:
    """Backward-compatible alias for ``_normalize_content``."""
    return _normalize_content(content)


def _last_ai_message(messages) -> Optional[AIMessage]:
    """Latest non-tool-call AIMessage in a messages list, or None."""
    for msg in reversed(messages or []):
        if isinstance(msg, AIMessage) and not getattr(msg, "tool_calls", None):
            return msg
    return None


def _last_ai_message_id(messages) -> Optional[str]:
    msg = _last_ai_message(messages)
    return getattr(msg, "id", None) if msg is not None else None


def _build_chat_context(entity_ids, response_text: str, web_citations: list) -> dict:
    """Pack the final {entity_ids, document_ids, web_citations} payload."""
    doc_ids = list({int(m) for m in re.findall(r'<source\s+doc_id=["\'](\d+)["\']>', response_text or "")})
    referenced = {m for m in re.findall(r'<source\s+web_id=["\']([^"\']+)["\']', response_text or "")}
    filtered_citations = [c for c in (web_citations or []) if c.get("id") in referenced] if referenced else []
    return {
        "type": "chat_context",
        "entity_ids": list(set(entity_ids or [])),
        "document_ids": doc_ids,
        "web_citations": filtered_citations,
    }


def _collect_web_citations(messages) -> list:
    """
    Walk the agent state messages, pull ``tavily_search`` ToolMessage artifacts,
    and return a deduped list of citations (later results overwrite earlier
    duplicates by cite_id).
    """
    seen: dict = {}
    for msg in messages or []:
        if not isinstance(msg, ToolMessage) or msg.name != "tavily_search":
            continue
        artifact = getattr(msg, "artifact", None) or {}
        if not isinstance(artifact, dict):
            continue
        for cite_id, meta in artifact.items():
            if isinstance(meta, dict) and meta.get("id"):
                seen[cite_id] = meta
    return list(seen.values())


# ---------------------------------------------------------------------------
# Shared Neon-safe PostgreSQL connection pool for Checkpointer + Memory Store
# ---------------------------------------------------------------------------

_pg_pool: Optional[AsyncConnectionPool] = None
_checkpointer: Optional[AsyncPostgresSaver] = None
_memory_store: Optional[AsyncPostgresStore] = None


def _build_psycopg_url() -> str:
    db_url = get_database_url()
    if db_url.startswith("postgresql+asyncpg://"):
        db_url = db_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    elif db_url.startswith("postgresql+psycopg://"):
        db_url = db_url.replace("postgresql+psycopg://", "postgresql://", 1)

    if is_remote_host(db_url) and "sslmode=" not in db_url:
        sep = "&" if "?" in db_url else "?"
        db_url = f"{db_url}{sep}sslmode=require"
    return db_url


async def _get_pg_pool() -> AsyncConnectionPool:
    """
    Get or create the shared psycopg AsyncConnectionPool for LangGraph
    persistence (short-term checkpointer + long-term memory store).
    """
    global _pg_pool
    if _pg_pool is not None:
        return _pg_pool

    db_url = _build_psycopg_url()
    pool = AsyncConnectionPool(
        conninfo=db_url,
        min_size=0,          # drain to zero to match Neon scale-to-zero
        max_size=6,
        max_idle=60.0,       # close idle conns before Neon idle suspend
        open=False,
        check=AsyncConnectionPool.check_connection,  # pre-ping dead sockets
        kwargs={
            "autocommit": True,
            "row_factory": dict_row,
            "prepare_threshold": 0,
        },
    )
    try:
        await pool.open(wait=True, timeout=15.0)
        _pg_pool = pool
        return _pg_pool
    except Exception:
        try:
            await pool.close()
        except Exception:
            pass
        raise


async def get_checkpointer() -> AsyncPostgresSaver:
    """Get or create the PostgreSQL short-term checkpointer (AsyncPostgresSaver)."""
    global _checkpointer
    if _checkpointer is not None:
        return _checkpointer

    try:
        logger.info("Initializing LangGraph PostgreSQL checkpointer...")
        pool = await _get_pg_pool()
        saver = AsyncPostgresSaver(pool)
        await saver.setup()
        _checkpointer = saver
        logger.info("LangGraph PostgreSQL checkpointer initialized successfully")
        return _checkpointer
    except Exception as e:
        logger.error("Failed to initialize checkpointer: %s", e, exc_info=True)
        _checkpointer = None
        raise


async def get_memory_store() -> AsyncPostgresStore:
    """Get or create the PostgreSQL long-term memory store (AsyncPostgresStore)."""
    global _memory_store
    if _memory_store is not None:
        return _memory_store

    try:
        logger.info("Initializing LangGraph PostgreSQL long-term memory store...")
        pool = await _get_pg_pool()
        store = AsyncPostgresStore(pool)
        await store.setup()
        _memory_store = store
        logger.info("LangGraph PostgreSQL long-term memory store initialized successfully")
        return _memory_store
    except Exception as e:
        logger.error("Failed to initialize long-term memory store: %s", e, exc_info=True)
        _memory_store = None
        raise


# ---------------------------------------------------------------------------
# ChatAgentService
# ---------------------------------------------------------------------------


class ChatAgentService:
    """
    Service for handling chat interactions using LangChain's ``create_agent``,
    YAML-driven model/middleware configuration, and PostgreSQL memory.
    """

    def __init__(self):
        logger.info("ChatAgentService initialized")

    async def _build_document_context(
        self,
        db_session,
        user_id: str,
        scope_type: Optional[str],
        scope_id: Optional[int],
        session_id: int,
    ) -> Optional[str]:
        """Build the scoped document context header when chatting on a specific doc."""
        if scope_type != "document" or not scope_id:
            return None

        try:
            doc_service = DocumentService(db_session)
            doc = await doc_service.get_document_by_id(user_id, scope_id)
            if not doc:
                logger.warning("[Session %s] Scoped document %s not found for priming", session_id, scope_id)
                return None

            context_parts = [
                "CURRENT CONTEXT (The user is specifically asking about this document):",
                f"Title: {doc.title or 'Untitled'}",
            ]
            if doc.url:
                context_parts.append(f"URL: {doc.url}")
            if doc.ai_is_about:
                context_parts.append(f"Summary: {doc.ai_is_about}")
            if doc.ai_markdown_content:
                context_parts.append(f"\nDocument Analysis:\n{doc.ai_markdown_content}")
            if doc.content:
                full_content = strip_html_and_clean(doc.content)
                if len(full_content) > 15000:
                    full_content = full_content[:15000] + "\n... [content truncated]"
                context_parts.append(f"\nFull Document Content:\n{full_content}")

            logger.info("[Session %s] Primed agent with context for document ID %s", session_id, doc.id)
            return "\n".join(context_parts)
        except Exception as prime_err:
            logger.error(
                "[Session %s] Error priming agent with document context: %s",
                session_id,
                prime_err,
                exc_info=True,
            )
            return None

    async def _run_research_workflow(
        self,
        *,
        db_session,
        user_id: str,
        session_id: int,
        brief: str,
        model_override: Optional[str] = None,
        thinking_level_override: Optional[str] = None,
    ) -> tuple[str, List[int]]:
        """Execute the multi-agent research workflow using GEMINI_REASONING_MODEL (Neon) from YAML."""
        from app.chat_workflows.research_multiagent_graph import (
            build_research_multiagent_graph,
            get_research_budget,
        )
        from app.models import ResearchSession

        budget = get_research_budget()

        research_session_id: Optional[int] = None
        extended_existing = False
        try:
            result = await db_session.execute(
                select(ResearchSession)
                .where(ResearchSession.chat_session_id == session_id)
                .where(ResearchSession.user_id == user_id)
                .order_by(ResearchSession.id.desc())
                .limit(1)
            )
            existing = result.scalar_one_or_none()
            if existing is not None:
                existing.status = "running"
                existing.final_response = None
                await db_session.commit()
                await db_session.refresh(existing)
                research_session_id = existing.id
                extended_existing = True
            else:
                rs = ResearchSession(
                    user_id=user_id,
                    brief=brief,
                    status="running",
                    chat_session_id=session_id,
                    budget=budget,
                )
                db_session.add(rs)
                await db_session.commit()
                await db_session.refresh(rs)
                research_session_id = rs.id
        except Exception as e:
            logger.error("Failed to prepare research session: %s", e, exc_info=True)
            return "Research dispatch failed: could not create research session.", []

        try:
            research_graph = build_research_multiagent_graph(checkpointer=None)
            initial_state: Dict[str, Any] = {
                "brief": brief,
                "user_id": user_id,
                "research_session_id": research_session_id,
                "subagent_results": [],
                "critic_loops": 0,
                "budget": budget,
            }
            if model_override:
                initial_state["model_override"] = model_override
            if thinking_level_override:
                initial_state["thinking_level_override"] = thinking_level_override

            run_config: Dict[str, Any] = {
                "configurable": {"thread_id": f"research_{research_session_id}"}
            }
            lf_handler = get_langfuse_handler()
            if lf_handler:
                run_config["callbacks"] = [lf_handler]
                run_config["run_name"] = "Research Multi-Agent"
                run_config["metadata"] = {
                    "research_session_id": str(research_session_id),
                    "user_id": str(user_id),
                    "brief": brief[:200],
                }
                run_config["tags"] = ["research_agent"]

            final_state = await research_graph.ainvoke(initial_state, config=run_config)
            final_response = final_state.get(
                "final_response", "Research completed but produced no response."
            )
            saved_doc_ids = final_state.get("saved_doc_ids") or []

            try:
                result = await db_session.execute(
                    select(ResearchSession).where(ResearchSession.id == research_session_id)
                )
                rs = result.scalar_one_or_none()
                if rs:
                    rs.status = "completed"
                    rs.final_response = final_response
                    new_sub_topics = final_state.get("plan") or []
                    if extended_existing:
                        existing_plan = (
                            (rs.plan or {}).get("sub_topics", [])
                            if isinstance(rs.plan, dict)
                            else []
                        )
                        rs.plan = {
                            "sub_topics": list(existing_plan) + list(new_sub_topics),
                            "last_follow_up_brief": brief,
                        }
                    else:
                        rs.plan = {"sub_topics": new_sub_topics}
                    await db_session.commit()
            except Exception as e:
                logger.error("Failed to update research session: %s", e)

            return final_response, saved_doc_ids
        except Exception as e:
            logger.error("Research workflow failed: %s", e, exc_info=True)
            try:
                result = await db_session.execute(
                    select(ResearchSession).where(ResearchSession.id == research_session_id)
                )
                rs = result.scalar_one_or_none()
                if rs:
                    rs.status = "failed"
                    await db_session.commit()
            except Exception:
                pass
            return f"Research workflow encountered an error: {e}", []

    async def get_suggestion(
        self,
        user_id: str,
        session_id: int,
        current_text: str,
        context: Optional[str] = None,
    ) -> str:
        """Get a Gmail-style ghost text completion suggestion."""
        if not current_text or len(current_text) < 3:
            return ""

        async with async_session() as db_session:
            try:
                chat_session_service = ChatSessionService(db_session)
                messages = await chat_session_service.get_session_messages(session_id, user_id)

                history_parts = []
                for msg in messages[-5:]:
                    role = "User" if msg.role == "user" else "Assistant"
                    history_parts.append(f"{role}: {strip_html_and_clean(msg.content)}")
                history = "\n".join(history_parts)

                llm, _, _ = build_chat_model(
                    role="summarizer",
                    temperature=0.0,
                    max_output_tokens=20,
                )

                db_prompt = get_prompt(PromptType.CHAT_AGENT_TYPE_AHEAD.value)
                if db_prompt:
                    system_prompt = db_prompt.system_prompt or "You are an AI writing assistant."
                    user_template = db_prompt.user_prompt
                    try:
                        user_prompt = user_template.format(
                            history=history,
                            context=context or "None",
                            current_text=current_text,
                        )
                    except (KeyError, ValueError):
                        user_prompt = f"{user_template}\n\nHistory: {history}\nContext: {context}\nTyping: {current_text}"
                    prompt = f"{system_prompt}\n\n{user_prompt}"
                else:
                    prompt_parts = [
                        "You are an AI writing assistant. Continue the user's thought following the provided conversation history.",
                        f"\nConversation History:\n{history}" if history else "",
                    ]
                    if context:
                        prompt_parts.append(f"\nAdditional Context: {context}")
                    prompt_parts.append(f"\nUser is currently typing: '{current_text}'")
                    prompt_parts.append(
                        "\nProvide ONLY the characters or words that complete the current thought from where it left off. "
                        "Do NOT repeat any part of the input text. Do NOT explain yourself. "
                        "The completion should feel natural and continue the specific sentence or phrase the user is currently typing. "
                        "If no good completion is found, return nothing."
                    )
                    prompt = "\n".join(filter(None, prompt_parts))

                lf_handler = get_langfuse_handler()
                callbacks = [lf_handler] if lf_handler else []

                response = await llm.ainvoke(
                    prompt,
                    config={
                        "callbacks": callbacks,
                        "run_name": PromptType.CHAT_AGENT_TYPE_AHEAD.value,
                    },
                )
                prediction = _normalize_content(response.content).strip()
                if prediction.startswith('"') and prediction.endswith('"'):
                    prediction = prediction[1:-1]
                if prediction.startswith("'") and prediction.endswith("'"):
                    prediction = prediction[1:-1]
                return prediction
            except Exception as e:
                logger.error("Error getting suggestion for session %s: %s", session_id, e, exc_info=True)
                return ""

    async def get_stream(
        self,
        session_id: int,
        message: str,
        user_id: str,
        skill_override: Optional[str] = None,
        model_override: Optional[str] = None,
        thinking_level_override: Optional[str] = None,
    ):
        """
        Stream agent responses for a chat message using LangChain's ``create_agent``
        with PostgreSQL short-term checkpointer + long-term memory store and
        YAML-configured model, thinking level, tools, and middleware.
        """
        logger.info(
            "Starting stream for session %s, user %s, skill=%s, model=%s, thinking=%s",
            session_id,
            user_id,
            skill_override,
            model_override,
            thinking_level_override,
        )

        db_session = async_session()
        try:
            chat_session_service = ChatSessionService(db_session)
            chat_session = await chat_session_service.get_session_by_id(session_id, user_id)

            if not chat_session:
                logger.error("Chat session %s not found for user %s", session_id, user_id)
                yield {"type": "error", "content": "Chat session not found."}
                return

            thread_id = chat_session.thread_id
            if not thread_id:
                thread_id = f"session_{session_id}_{uuid.uuid4().hex[:8]}"
                chat_session.thread_id = thread_id
                await db_session.commit()
                await db_session.refresh(chat_session)
                logger.info("Generated new thread_id for session %s: %s", session_id, thread_id)

            skills = get_all_skills()
            default_skill = get_default_skill()
            active_skill_key = skill_override if (skill_override in skills) else default_skill
            active_skill_cfg = skills.get(active_skill_key)

            # --- /research skill short-circuit (multi-agent Neon workflow) ---
            if active_skill_cfg and getattr(active_skill_cfg, "research", False):
                yield {
                    "type": "status",
                    "status_type": "researching",
                    "content": "Researching the web for fresh sources...",
                }
                brief = re.sub(r"^/research\s*", "", message or "", flags=re.IGNORECASE).strip() or message
                final_response, saved_doc_ids = await self._run_research_workflow(
                    db_session=db_session,
                    user_id=user_id,
                    session_id=session_id,
                    brief=brief,
                    model_override=model_override,
                    thinking_level_override=thinking_level_override,
                )
                yield {"type": "content", "content": final_response}
                yield {
                    "type": "chat_context",
                    "entity_ids": [],
                    "document_ids": saved_doc_ids,
                    "web_citations": [],
                }
                return

            # --- Standard chat: YAML-driven create_agent ---
            cfg = get_agent_config()
            mem_cfg = cfg.memory or {}
            short_term_enabled = bool((mem_cfg.get("short_term") or {}).get("enabled", True))
            long_term_enabled = bool((mem_cfg.get("long_term") or {}).get("enabled", True))

            checkpointer = await get_checkpointer() if short_term_enabled else None
            store = await get_memory_store() if long_term_enabled else None

            retrieve_tool = create_retrieve_documents_tool(
                user_id=user_id,
                scope_type=chat_session.scope_type or "all_library",
                scope_id=chat_session.scope_id,
                db_session=db_session,
            )
            kg_tool = create_knowledge_graph_tool(user_id=user_id, db_session=db_session)

            document_context = await self._build_document_context(
                db_session=db_session,
                user_id=user_id,
                scope_type=chat_session.scope_type,
                scope_id=chat_session.scope_id,
                session_id=session_id,
            )

            try:
                agent, model_spec, resolved_thinking, skill_cfg = build_chat_agent(
                    checkpointer=checkpointer,
                    store=store,
                    retrieve_tool=retrieve_tool,
                    kg_tool=kg_tool,
                    user_id=user_id,
                    skill_override=skill_override,
                    document_context=document_context,
                    model_override=model_override,
                    thinking_level_override=thinking_level_override,
                    config=cfg,
                )
            except Exception as e:
                logger.error("Failed to create chat agent: %s", e, exc_info=True)
                yield {"type": "error", "content": "Failed to create chat agent."}
                return

            # Rewrite bare slash command (e.g. "/fact_check") into the skill's slash_instruction
            effective_message = message
            if skill_override and skill_cfg and getattr(skill_cfg, "slash_instruction", None):
                clean = re.sub(r"<[^>]+>", "", str(message or "")).strip()
                remaining = re.sub(r"^/\w+\s*", "", clean).strip()
                if not remaining:
                    effective_message = skill_cfg.slash_instruction

            input_messages = [HumanMessage(content=effective_message)]

            try:
                lf_handler = get_langfuse_handler()
                run_config: Dict[str, Any] = {
                    "configurable": {
                        "thread_id": thread_id,
                        "user_id": str(user_id),
                    }
                }
                if lf_handler:
                    run_config["callbacks"] = [lf_handler]
                    run_config["run_name"] = (
                        getattr(skill_cfg, "prompt_type", None)
                        or PromptType.CHAT_AGENT_SYSTEM.value
                    )
                    run_config["metadata"] = {
                        "session_id": str(session_id),
                        "user_id": str(user_id),
                        "thread_id": thread_id,
                        "scope_type": chat_session.scope_type,
                        "scope_id": str(chat_session.scope_id) if chat_session.scope_id else None,
                        "skill_override": skill_override,
                        "model": model_spec.resolved_model_id(),
                        "thinking_level": resolved_thinking,
                    }
                    tags = [f"model:{model_spec.id}"]
                    if resolved_thinking:
                        tags.append(f"thinking:{resolved_thinking}")
                    if skill_override:
                        tags.append(f"skill:{skill_override}")
                    run_config["tags"] = tags

                prior_last_ai_id: Optional[str] = None
                if checkpointer is not None:
                    prior = await agent.aget_state(run_config)
                    prior_messages = (prior.values or {}).get("messages") or []
                    prior_last_ai_id = _last_ai_message_id(prior_messages)

                streamed_any_token = False
                last_values_messages: List[Any] = []
                emitted_tool_call_ids: set = set()

                async for stream_type, data in agent.astream(
                    {"messages": input_messages},
                    config=run_config,
                    stream_mode=["messages", "values"],
                ):
                    if stream_type == "messages":
                        message_chunk, metadata = data
                        # Only emit user-facing tokens from create_agent's main LLM node
                        if metadata.get("langgraph_node") != "model":
                            continue
                        if not isinstance(message_chunk, AIMessageChunk):
                            continue
                        if message_chunk.tool_call_chunks:
                            for tc_chunk in message_chunk.tool_call_chunks:
                                tc_name = tc_chunk.get("name")
                                tc_id = tc_chunk.get("id") or tc_name
                                if tc_name and tc_id not in emitted_tool_call_ids:
                                    emitted_tool_call_ids.add(tc_id)
                                    status_text = _TOOL_STATUS_MESSAGES.get(
                                        tc_name, f"Running {tc_name}..."
                                    )
                                    yield {
                                        "type": "status",
                                        "status_type": "tool",
                                        "content": status_text,
                                    }
                            continue
                        token = _normalize_content(message_chunk.content)
                        if token:
                            streamed_any_token = True
                            yield {"type": "token", "content": token}
                        continue

                    if stream_type == "values" and isinstance(data, dict):
                        last_values_messages = data.get("messages") or last_values_messages

                if checkpointer is not None:
                    final = await agent.aget_state(run_config)
                    final_messages = (final.values or {}).get("messages") or last_values_messages
                else:
                    final_messages = last_values_messages

                answer_msg = _last_ai_message(final_messages)
                same_as_prior = (
                    answer_msg is not None
                    and prior_last_ai_id is not None
                    and getattr(answer_msg, "id", None) == prior_last_ai_id
                )
                if answer_msg is None or same_as_prior:
                    logger.error("[Session %s] Stream produced no new AIMessage", session_id)
                    yield {"type": "error", "content": "Failed to generate a response. Please try again."}
                    return

                answer = _normalize_content(answer_msg.content).strip()
                if not streamed_any_token and answer:
                    yield {"type": "content", "content": answer}

                web_citations = _collect_web_citations(final_messages)
                yield _build_chat_context([], answer, web_citations)

                logger.info(
                    "[Session %s] Stream completed (model=%s, thinking=%s, chars=%d)",
                    session_id,
                    model_spec.resolved_model_id(),
                    resolved_thinking,
                    len(answer),
                )

            except RetryError as e:
                logger.error("Network error while contacting AI service: %s", e, exc_info=True)
                yield {
                    "type": "error",
                    "content": "I'm having trouble connecting to the AI service. Please check the backend's network connection and DNS settings.",
                }
            except Exception as e:
                logger.error("Error during agent streaming: %s", e, exc_info=True)
                yield {"type": "error", "content": f"\n\nError: {str(e)}"}
        finally:
            await db_session.close()


_chat_agent_service: Optional[ChatAgentService] = None


def get_chat_agent_service() -> ChatAgentService:
    """Get the chat agent service instance, creating it if it doesn't exist."""
    global _chat_agent_service
    if _chat_agent_service is None:
        try:
            enable_langsmith_tracing()
            _chat_agent_service = ChatAgentService()
            logger.info("ChatAgentService initialized successfully")
        except Exception as e:
            logger.error("Failed to create ChatAgentService: %s", e, exc_info=True)
            raise

    return _chat_agent_service

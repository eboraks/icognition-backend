"""
YAML-driven LangChain ``create_agent`` chat agent builder.

Replaces the custom hand-wired ``StateGraph`` in ``research_graph.py`` with
LangChain's out-of-the-box ``create_agent``, configured entirely from
``backend/agent/agent_config.yaml``:

- Short-term memory: ``AsyncPostgresSaver`` (thread-scoped checkpoints)
- Long-term memory: ``AsyncPostgresStore`` (cross-session user memory + tools)
- Middleware: dynamic skill/context/memory prompt, ``ContextEditingMiddleware``,
  ``SummarizationMiddleware``, ``ModelRetryMiddleware``, ``ToolRetryMiddleware``,
  ``ModelFallbackMiddleware``, and ``ToolCallLimitMiddleware``
- Tools: library retrieval, social post fetch, Tavily search/extract, KG lookup,
  and long-term memory tools.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, List, Optional, Sequence

from langchain.agents import create_agent
from langchain.agents.middleware import (
    ClearToolUsesEdit,
    ContextEditingMiddleware,
    ModelFallbackMiddleware,
    ModelRequest,
    ModelRetryMiddleware,
    SummarizationMiddleware,
    ToolCallLimitMiddleware,
    ToolRetryMiddleware,
    dynamic_prompt,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.tools import tool
from langgraph.store.base import BaseStore

from app.chat_workflows.tavily_tools import get_tavily_extract_tool, get_tavily_search_tool
from app.chat_workflows.tools import create_fetch_social_post_tool
from app.services.agent_config_service import (
    AgentAppConfig,
    ModelSpec,
    build_chat_model,
    get_agent_config,
)
from app.services.prompt_service import get_all_skills, get_default_skill, get_prompt
from app.utils.logging import get_logger

logger = get_logger(__name__)


def resolve_skill_system_prompt(skill_override: Optional[str] = None) -> tuple[str, Any]:
    """
    Resolve the system prompt text and skill config from ``backend/agent/prompts/``.
    """
    skills = get_all_skills()
    default_key = get_default_skill()
    skill_key = skill_override if (skill_override and skill_override in skills) else default_key
    skill_config = skills.get(skill_key) or skills.get(default_key)

    if skill_config is None:
        return "You are a helpful research assistant.", None

    yaml_prompt = get_prompt(skill_config.prompt_type)
    if yaml_prompt:
        text = yaml_prompt.system_prompt or ""
        if yaml_prompt.user_prompt:
            text += f"\n\n{yaml_prompt.user_prompt}"
        return text, skill_config

    if skill_config.prompt_text:
        return skill_config.prompt_text, skill_config

    return "You are a helpful research assistant.", skill_config


def create_memory_tools(
    store: BaseStore,
    user_id: str,
    namespace_prefix: str = "memories",
) -> List[Any]:
    """
    Create cross-session long-term memory tools backed by ``AsyncPostgresStore``.
    Memories are strictly isolated per ``user_id`` via namespace ``(namespace_prefix, user_id)``.
    """
    namespace = (namespace_prefix, str(user_id))

    @tool
    async def remember_user_fact(fact: str, category: str = "preference") -> str:
        """
        Save a durable fact, preference, writing style, or recurring goal about
        the user so it is remembered across future chat sessions.

        Use this ONLY for information worth remembering long-term (e.g. tone
        preferences, role/industry, explicit "remember that..." requests). Do
        not save transient single-turn details.

        Args:
            fact: Concise statement of the preference or fact to remember.
            category: Category tag such as "preference", "style", "profile", or "topic".
        """
        cleaned = (fact or "").strip()
        if not cleaned:
            return "Nothing saved: fact was empty."
        key = f"mem_{uuid.uuid4().hex[:12]}"
        payload = {
            "fact": cleaned,
            "category": (category or "preference").strip()[:40],
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            await store.aput(namespace, key, payload)
            return f"Saved to long-term memory ({payload['category']}): {cleaned}"
        except Exception as e:
            logger.error("Failed to save user memory: %s", e, exc_info=True)
            return f"Could not save memory: {e}"

    @tool
    async def search_user_memories(query: str = "") -> str:
        """
        Search the user's long-term saved memories (preferences, profile facts,
        past notes across sessions).

        Args:
            query: Optional keyword or topic to filter memories; empty returns recent memories.
        """
        try:
            items = await store.asearch(namespace, limit=25)
            if not items:
                return "No saved long-term memories found for this user."

            q = (query or "").strip().lower()
            matched = []
            for item in items:
                val = item.value if isinstance(item.value, dict) else {}
                fact_text = str(val.get("fact", ""))
                cat = str(val.get("category", "memory"))
                if not q or q in fact_text.lower() or q in cat.lower():
                    matched.append(f"- [{cat}] {fact_text}")

            if not matched:
                return f"No long-term memories matched '{query}'."
            return "User long-term memories:\n" + "\n".join(matched[:15])
        except Exception as e:
            logger.error("Failed to search user memories: %s", e, exc_info=True)
            return f"Could not search memories: {e}"

    return [remember_user_fact, search_user_memories]


def _build_dynamic_prompt_middleware(
    base_system_prompt: str,
    document_context: Optional[str],
    store: Optional[BaseStore],
    user_id: Optional[str],
    namespace_prefix: str,
    max_recalled_memories: int,
):
    """
    Build a ``@dynamic_prompt`` middleware that composes:
    1. Scoped document context (when chatting about a specific saved document)
    2. Skill system prompt (from YAML)
    3. Recalled long-term user memories from ``AsyncPostgresStore``
    """

    @dynamic_prompt
    async def skill_context_and_memory_prompt(request: ModelRequest) -> str:
        parts: List[str] = []
        if document_context:
            parts.append(document_context)
        if base_system_prompt:
            parts.append(base_system_prompt)

        if store is not None and user_id and max_recalled_memories > 0:
            try:
                items = await store.asearch(
                    (namespace_prefix, str(user_id)),
                    limit=max_recalled_memories,
                )
                memory_lines = []
                for item in items or []:
                    val = item.value if isinstance(item.value, dict) else {}
                    fact = str(val.get("fact", "")).strip()
                    if fact:
                        cat = str(val.get("category", "memory"))
                        memory_lines.append(f"- [{cat}] {fact}")
                if memory_lines:
                    parts.append(
                        "USER LONG-TERM MEMORY (preferences & facts saved across sessions):\n"
                        + "\n".join(memory_lines)
                    )
            except Exception as e:
                logger.warning("Long-term memory recall skipped due to error: %s", e)

        return "\n\n---\n\n".join(parts)

    return skill_context_and_memory_prompt


def build_middleware_stack(
    cfg: AgentAppConfig,
    *,
    base_system_prompt: str,
    document_context: Optional[str] = None,
    store: Optional[BaseStore] = None,
    user_id: Optional[str] = None,
    primary_model_id: Optional[str] = None,
    summarizer_llm: Optional[BaseChatModel] = None,
    fallback_llm: Optional[BaseChatModel] = None,
) -> List[Any]:
    """
    Assemble the middleware stack purely from ``agent_config.yaml``.
    """
    mw: List[Any] = []
    mem_cfg = cfg.memory or {}
    long_term_cfg = mem_cfg.get("long_term") or {}
    mw_cfg = cfg.middleware or {}

    # 1. Dynamic prompt (skill + document context + long-term memory recall)
    mw.append(
        _build_dynamic_prompt_middleware(
            base_system_prompt=base_system_prompt,
            document_context=document_context,
            store=store if long_term_cfg.get("enabled", True) else None,
            user_id=user_id,
            namespace_prefix=str(long_term_cfg.get("namespace_prefix", "memories")),
            max_recalled_memories=int(long_term_cfg.get("max_recalled_memories", 8)),
        )
    )

    # 2. Context editing (clear stale tool outputs to keep context lean)
    ce_cfg = mw_cfg.get("context_editing") or {}
    if ce_cfg.get("enabled", True):
        mw.append(
            ContextEditingMiddleware(
                edits=[
                    ClearToolUsesEdit(
                        trigger=int(ce_cfg.get("trigger_tokens", 40000)),
                        clear_at_least=int(ce_cfg.get("clear_at_least", 0)),
                        keep=int(ce_cfg.get("keep_tool_uses", 3)),
                        clear_tool_inputs=bool(ce_cfg.get("clear_tool_inputs", False)),
                        exclude_tools=tuple(ce_cfg.get("exclude_tools") or ()),
                        placeholder=str(
                            ce_cfg.get(
                                "placeholder",
                                "[earlier tool output cleared to save context]",
                            )
                        ),
                    )
                ]
            )
        )

    # 3. Conversation summarization (prevents runaway token growth on long threads)
    sum_cfg = mw_cfg.get("summarization") or {}
    if sum_cfg.get("enabled", True):
        if summarizer_llm is None:
            summarizer_llm, _, _ = build_chat_model(role="summarizer", config=cfg)
        mw.append(
            SummarizationMiddleware(
                model=summarizer_llm,
                trigger=("tokens", int(sum_cfg.get("trigger_tokens", 60000))),
                keep=("messages", int(sum_cfg.get("keep_messages", 20))),
            )
        )

    # 4. Model retry (transient API/network errors)
    mr_cfg = mw_cfg.get("model_retry") or {}
    if mr_cfg.get("enabled", True):
        mw.append(
            ModelRetryMiddleware(
                max_retries=int(mr_cfg.get("max_retries", 2)),
                backoff_factor=float(mr_cfg.get("backoff_factor", 2.0)),
                initial_delay=float(mr_cfg.get("initial_delay", 1.0)),
                max_delay=float(mr_cfg.get("max_delay", 15.0)),
                on_failure=str(mr_cfg.get("on_failure", "continue")),
            )
        )

    # 5. Tool retry (transient Tavily/HTTP/DB hiccups)
    tr_cfg = mw_cfg.get("tool_retry") or {}
    if tr_cfg.get("enabled", True):
        mw.append(
            ToolRetryMiddleware(
                max_retries=int(tr_cfg.get("max_retries", 2)),
                backoff_factor=float(tr_cfg.get("backoff_factor", 2.0)),
                initial_delay=float(tr_cfg.get("initial_delay", 1.0)),
                max_delay=float(tr_cfg.get("max_delay", 15.0)),
                on_failure=str(tr_cfg.get("on_failure", "continue")),
            )
        )

    # 6. Model fallback (only when fallback differs from the primary model)
    fb_cfg = mw_cfg.get("model_fallback") or {}
    if fb_cfg.get("enabled", True):
        if fallback_llm is None:
            fb_spec = cfg.get_model(cfg.defaults.fallback_model)
            if fb_spec.resolved_model_id() != primary_model_id:
                fallback_llm, _, _ = build_chat_model(role="fallback", config=cfg)
        if fallback_llm is not None:
            mw.append(ModelFallbackMiddleware(fallback_llm))

    # 7. Tool call budget guard
    tcl_cfg = mw_cfg.get("tool_call_limit") or {}
    if tcl_cfg.get("enabled", True):
        mw.append(
            ToolCallLimitMiddleware(
                run_limit=int(tcl_cfg.get("run_limit", 8)),
                exit_behavior=str(tcl_cfg.get("exit_behavior", "continue")),
            )
        )

    return mw


def build_chat_agent(
    *,
    checkpointer=None,
    store: Optional[BaseStore] = None,
    retrieve_tool=None,
    kg_tool=None,
    user_id: Optional[str] = None,
    skill_override: Optional[str] = None,
    document_context: Optional[str] = None,
    model_override: Optional[str] = None,
    thinking_level_override: Optional[str] = None,
    llm_override: Optional[BaseChatModel] = None,
    extra_tools: Optional[Sequence[Any]] = None,
    config: Optional[AgentAppConfig] = None,
) -> tuple[Any, ModelSpec, Optional[str], Any]:
    """
    Build the compiled LangChain ``create_agent`` driven by ``agent_config.yaml``.

    Returns:
        ``(compiled_agent, model_spec, resolved_thinking_level, skill_config)``
    """
    cfg = config or get_agent_config()

    if llm_override is not None:
        llm = llm_override
        model_spec = cfg.get_model(model_override, fallback_key=cfg.defaults.chat_model)
        resolved_thinking = model_spec.resolve_thinking_level(
            thinking_level_override or cfg.defaults.chat_thinking_level
        )
    else:
        llm, model_spec, resolved_thinking = build_chat_model(
            model_key=model_override,
            thinking_level=thinking_level_override,
            role="chat",
            config=cfg,
        )

    base_system_prompt, skill_config = resolve_skill_system_prompt(skill_override)

    # Assemble tools according to YAML toggles
    tool_flags = cfg.tools or {}
    tools: List[Any] = []
    if tool_flags.get("retrieve_documents", True) and retrieve_tool is not None:
        tools.append(retrieve_tool)
    if tool_flags.get("fetch_social_post", True):
        tools.append(create_fetch_social_post_tool())
    if tool_flags.get("tavily_search", True):
        tavily_search = get_tavily_search_tool()
        if tavily_search is not None:
            tools.append(tavily_search)
    if tool_flags.get("tavily_extract", True):
        tavily_extract = get_tavily_extract_tool()
        if tavily_extract is not None:
            tools.append(tavily_extract)
    if tool_flags.get("knowledge_graph", True) and kg_tool is not None:
        tools.append(kg_tool)

    mem_cfg = cfg.memory or {}
    short_term_enabled = bool((mem_cfg.get("short_term") or {}).get("enabled", True))
    long_term_cfg = mem_cfg.get("long_term") or {}
    long_term_enabled = bool(long_term_cfg.get("enabled", True))

    effective_checkpointer = checkpointer if short_term_enabled else None
    effective_store = store if long_term_enabled else None

    if (
        effective_store is not None
        and user_id
        and long_term_cfg.get("include_memory_tools", True)
    ):
        tools.extend(
            create_memory_tools(
                store=effective_store,
                user_id=user_id,
                namespace_prefix=str(long_term_cfg.get("namespace_prefix", "memories")),
            )
        )

    if extra_tools:
        tools.extend(extra_tools)

    middleware = build_middleware_stack(
        cfg,
        base_system_prompt=base_system_prompt,
        document_context=document_context,
        store=effective_store,
        user_id=user_id,
        primary_model_id=model_spec.resolved_model_id(),
        summarizer_llm=llm_override if llm_override is not None else None,
        fallback_llm=None,
    )

    agent = create_agent(
        model=llm,
        tools=tools,
        middleware=middleware,
        checkpointer=effective_checkpointer,
        store=effective_store,
        name="icognition_chat_agent",
    )

    logger.info(
        "Built create_agent (model=%s, thinking=%s, skill=%s, tools=%d, middleware=%d, "
        "short_mem=%s, long_mem=%s)",
        model_spec.resolved_model_id(),
        resolved_thinking,
        getattr(skill_config, "key", "default"),
        len(tools),
        len(middleware),
        effective_checkpointer is not None,
        effective_store is not None,
    )

    return agent, model_spec, resolved_thinking, skill_config

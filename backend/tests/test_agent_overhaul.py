"""
Unit tests for the YAML-driven LangChain ``create_agent`` overhaul:
- ``backend/agent/agent_config.yaml`` loading, hot-reload, and env-var overrides
  (including ``GEMINI_REASONING_MODEL`` for research / Neon)
- Default model resolution (Hydrogen + medium) & user override validation
- Middleware stack assembly (dynamic prompt, ContextEditing, Summarization,
  ModelRetry, ToolRetry, ModelFallback, ToolCallLimit)
- Short-term (InMemorySaver / AsyncPostgresSaver) + long-term (InMemoryStore /
  AsyncPostgresStore) memory tools and recall
- ``_normalize_content`` skipping Gemini thinking blocks
- ``GET /api/v1/chat/config`` route contract
"""

from __future__ import annotations

from pathlib import Path

import pytest
from langchain.agents.middleware import (
    ContextEditingMiddleware,
    ModelFallbackMiddleware,
    ModelRetryMiddleware,
    SummarizationMiddleware,
    ToolCallLimitMiddleware,
    ToolRetryMiddleware,
)
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore

from app.api.routes.chat import get_chat_config
from app.chat_workflows.chat_agent import (
    build_chat_agent,
    build_middleware_stack,
    create_memory_tools,
)
from app.services.agent_config_service import (
    build_chat_model,
    get_agent_config,
    reload_agent_config,
)
from app.services.chat_agent_service import _normalize_content


def test_agent_config_defaults_and_public_schema():
    cfg = reload_agent_config()

    assert cfg.defaults.chat_model == "hydrogen"
    assert cfg.defaults.chat_thinking_level == "medium"
    assert cfg.defaults.research_model == "neon"
    assert cfg.defaults.research_thinking_level == "high"

    public = cfg.to_public_dict()
    assert public["default_model"] == "hydrogen"
    assert public["default_thinking_level"] == "medium"
    assert public["research_model"] == "neon"
    assert public["research_thinking_level"] == "high"

    selectable_ids = [m["id"] for m in public["models"]]
    assert "hydrogen" in selectable_ids
    assert "neon" in selectable_ids
    assert "flash-lite" not in selectable_ids  # internal-only


def test_build_chat_model_hydrogen_default_and_overrides(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    monkeypatch.delenv("GEMINI_REASONING_MODEL", raising=False)
    monkeypatch.delenv("GEMINI_HYDROGEN_MODEL", raising=False)

    # Default chat -> Hydrogen + medium
    llm, spec, thinking = build_chat_model(role="chat")
    assert spec.id == "hydrogen"
    assert llm.model == "gemini-4-hydrogen"
    assert thinking == "medium"
    assert llm.reasoning_effort == "medium"

    # Explicit override -> Neon + xhigh
    llm_neon, spec_neon, thinking_neon = build_chat_model(
        model_key="neon", thinking_level="xhigh", role="chat"
    )
    assert spec_neon.id == "neon"
    assert llm_neon.model == "gemini-4-neon"
    assert thinking_neon == "xhigh"
    assert llm_neon.reasoning_effort == "xhigh"

    # Invalid thinking level for Neon ('minimal' is not in Neon's list) falls back to Neon default ('high')
    _, _, fallback_thinking = build_chat_model(
        model_key="neon", thinking_level="minimal", role="chat"
    )
    assert fallback_thinking == "high"

    # Unknown model falls back cleanly to chat default
    _, spec_unknown, _ = build_chat_model(model_key="nonexistent-model", role="chat")
    assert spec_unknown.id == "hydrogen"


def test_research_role_uses_gemini_reasoning_model_env(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_REASONING_MODEL", "gemini-4-neon-custom")

    llm, spec, thinking = build_chat_model(role="research")
    assert spec.id == "neon"
    assert llm.model == "gemini-4-neon-custom"
    assert thinking == "high"


def test_yaml_override_without_code_changes(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    custom_yaml = tmp_path / "custom_agent.yaml"
    custom_yaml.write_text(
        """
defaults:
  chat_model: "my-custom"
  chat_thinking_level: "low"
  research_model: "my-custom"
  research_thinking_level: "high"
  summarizer_model: "my-custom"
  fallback_model: "my-custom"
models:
  - id: "my-custom"
    label: "My Custom Model"
    short_label: "Custom"
    model_id: "gemini-4-hydrogen"
    selectable: true
    default_thinking_level: "low"
    thinking_levels: ["low", "high"]
agent:
  memory:
    short_term: { enabled: false }
    long_term: { enabled: false }
  middleware:
    summarization: { enabled: false }
    context_editing: { enabled: false }
    model_retry: { enabled: true, max_retries: 1 }
    tool_retry: { enabled: false }
    model_fallback: { enabled: false }
    tool_call_limit: { enabled: false }
  tools:
    retrieve_documents: false
    fetch_social_post: false
    tavily_search: false
    tavily_extract: false
    knowledge_graph: false
""",
        encoding="utf-8",
    )

    cfg = get_agent_config(config_path=custom_yaml)
    llm, spec, thinking = build_chat_model(config=cfg)
    assert spec.id == "my-custom"
    assert thinking == "low"
    assert llm.reasoning_effort == "low"

    mw = build_middleware_stack(
        cfg, base_system_prompt="hi", primary_model_id=spec.resolved_model_id()
    )
    # Only dynamic_prompt + ModelRetryMiddleware enabled
    assert len(mw) == 2
    assert any(isinstance(m, ModelRetryMiddleware) for m in mw)
    assert not any(isinstance(m, ContextEditingMiddleware) for m in mw)


def test_default_middleware_stack_includes_all_configured_middlewares(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    cfg = reload_agent_config()
    mw = build_middleware_stack(
        cfg,
        base_system_prompt="You are helpful.",
        primary_model_id="gemini-4-hydrogen",
    )

    types = [type(m) for m in mw]
    assert ContextEditingMiddleware in types
    assert SummarizationMiddleware in types
    assert ModelRetryMiddleware in types
    assert ToolRetryMiddleware in types
    assert ModelFallbackMiddleware in types
    assert ToolCallLimitMiddleware in types


@pytest.mark.asyncio
async def test_long_term_memory_tools_persist_and_isolate_by_user():
    store = InMemoryStore()
    alice_tools = create_memory_tools(store, user_id="alice")
    bob_tools = create_memory_tools(store, user_id="bob")

    alice_remember, alice_search = alice_tools
    _, bob_search = bob_tools

    res = await alice_remember.ainvoke(
        {"fact": "Prefers concise bullet summaries", "category": "style"}
    )
    assert "Saved to long-term memory" in res

    alice_hits = await alice_search.ainvoke({"query": "bullet"})
    assert "Prefers concise bullet summaries" in alice_hits

    bob_hits = await bob_search.ainvoke({"query": "bullet"})
    assert "No saved long-term memories" in bob_hits


@pytest.mark.asyncio
async def test_build_chat_agent_compiles_with_short_and_long_memory(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    checkpointer = InMemorySaver()
    store = InMemoryStore()

    agent, spec, thinking, _ = build_chat_agent(
        checkpointer=checkpointer,
        store=store,
        user_id="user-1",
        document_context="CURRENT CONTEXT: Sample doc",
    )
    assert spec.id == "hydrogen"
    assert thinking == "medium"
    assert "model" in agent.nodes


def test_normalize_content_skips_thinking_blocks():
    payload = [
        {"type": "thinking", "thinking": "Internal scratchpad", "text": "Should not leak"},
        {"type": "reasoning", "text": "Also hidden"},
        {"type": "text", "text": "Final answer."},
    ]
    assert _normalize_content(payload) == "Final answer."


@pytest.mark.asyncio
async def test_chat_config_endpoint():
    data = await get_chat_config()
    assert data["default_model"] == "hydrogen"
    assert data["default_thinking_level"] == "medium"
    assert data["research_model"] == "neon"
    assert len(data["models"]) >= 2

"""
Research multi-agent LangGraph workflow.

Plan-and-Execute + Supervisor architecture:
  planner -> supervisor (fan out via Send) -> [parallel sub-agents] -> coverage_critic -> writer

Models and budgets are driven by ``backend/agent/agent_config.yaml``:
- Planner, coverage critic, and writer default to the ``research`` role
  (Gemini 4 Neon via ``GEMINI_REASONING_MODEL`` with high thinking).
- Parallel sub-agents default to ``research_subagent`` (Gemini 4 Hydrogen).
"""

from __future__ import annotations

import json
import re
from typing import Annotated, Any, Dict, List, Optional, TypedDict

from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.constants import Send
from langgraph.graph import END, START, StateGraph
from sqlalchemy import text

from app.chat_workflows.research_subagent import run_subagent
from app.services.agent_config_service import build_chat_model, get_agent_config
from app.services.prompt_service import get_prompt
from app.services.prompt_utils import PromptType
from app.utils.langfuse_worker import get_langfuse_handler
from app.utils.logging import get_logger

logger = get_logger(__name__)

# Fallback constants if YAML omits research budget keys
DEFAULT_MAX_SUBAGENTS = 3
DEFAULT_MAX_TOOL_CALLS_PER_SUBAGENT = 4
DEFAULT_MAX_CRITIC_LOOPS = 1


def get_research_budget() -> Dict[str, int]:
    """Read research pipeline budget caps from ``agent_config.yaml``."""
    cfg = get_agent_config()
    r = cfg.research or {}
    return {
        "max_subagents": int(r.get("max_subagents", DEFAULT_MAX_SUBAGENTS)),
        "max_tool_calls_per_subagent": int(
            r.get("max_tool_calls_per_subagent", DEFAULT_MAX_TOOL_CALLS_PER_SUBAGENT)
        ),
        "max_critic_loops": int(r.get("max_critic_loops", DEFAULT_MAX_CRITIC_LOOPS)),
    }


def _extract_text(content: Any) -> str:
    """Flatten Gemini response content blocks while skipping thinking blocks."""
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
            else:
                txt = getattr(item, "text", None)
                if txt:
                    parts.append(str(txt))
        return "".join(parts)
    return str(content)


def _create_llm(
    temperature: float = 0.2,
    max_output_tokens: int = 4096,
    *,
    model_override: Optional[str] = None,
    thinking_level_override: Optional[str] = None,
) -> ChatGoogleGenerativeAI:
    """
    Create the research reasoning LLM from ``agent_config.yaml``.
    Defaults to the ``research`` role (Gemini 4 Neon via ``GEMINI_REASONING_MODEL``).
    """
    lf_handler = get_langfuse_handler()
    callbacks = [lf_handler] if lf_handler else None
    llm, _, _ = build_chat_model(
        model_key=model_override,
        thinking_level=thinking_level_override,
        role="research",
        temperature=temperature,
        max_output_tokens=max_output_tokens,
        callbacks=callbacks,
    )
    return llm


def _list_append_reducer(left: List[Any], right: List[Any]) -> List[Any]:
    """Reducer that appends new items to a list (used for parallel sub-agent results)."""
    if left is None:
        left = []
    if right is None:
        return left
    return left + right


class ResearchState(TypedDict, total=False):
    brief: str
    user_id: str
    research_session_id: int
    plan: List[Dict[str, str]]
    subagent_results: Annotated[List[Dict[str, Any]], _list_append_reducer]
    critic_loops: int
    coverage_complete: bool
    final_response: str
    saved_doc_ids: List[int]
    budget: Dict[str, int]
    model_override: Optional[str]
    thinking_level_override: Optional[str]
    planner_raw_response: str
    research_error: str


# ----------------------------------------------------------------------
# Nodes
# ----------------------------------------------------------------------


async def planner_node(state: ResearchState) -> Dict[str, Any]:
    """Decompose the brief into sub-topics using the configured research model (Neon)."""
    brief = state["brief"]
    budget = state.get("budget") or get_research_budget()
    max_subagents = budget.get("max_subagents", DEFAULT_MAX_SUBAGENTS)

    cfg = get_agent_config()
    planner_tokens = int((cfg.research or {}).get("planner_max_output_tokens", 4096))

    llm = _create_llm(
        temperature=0.2,
        max_output_tokens=planner_tokens,
        model_override=state.get("model_override"),
        thinking_level_override=state.get("thinking_level_override"),
    )

    prompt_obj = get_prompt(PromptType.CHAT_RESEARCH_PLANNER.value)
    if not prompt_obj:
        raise ValueError(
            f"Missing prompt: {PromptType.CHAT_RESEARCH_PLANNER.value}. "
            "Add it to backend/agent/prompts/research.yaml"
        )
    system_text = prompt_obj.system_prompt
    user_text = prompt_obj.user_prompt.format(brief=brief)

    content = ""
    llm_error: Optional[str] = None
    try:
        response = await llm.ainvoke(
            [
                {"role": "system", "content": system_text},
                {"role": "user", "content": user_text},
            ]
        )
        content = _extract_text(response.content)
        plan = _parse_plan(content)
    except Exception as e:
        llm_error = str(e)
        logger.error("Planner LLM call failed: %s", e)
        plan = []

    plan = plan[:max_subagents]

    if not plan:
        logger.error(
            "Planner returned empty plan for brief=%r. llm_error=%s raw_response=%r",
            brief[:200],
            llm_error,
            content,
        )
        reason = (
            f"Planner LLM call failed: {llm_error}"
            if llm_error
            else "Planner returned no sub-topics (likely truncated output)."
        )
        return {
            "plan": [],
            "planner_raw_response": content,
            "research_error": reason,
        }

    logger.info("Planner generated %d sub-topics for brief: %s", len(plan), brief[:80])
    return {"plan": plan}


def _parse_plan(content: str) -> List[Dict[str, str]]:
    """Parse the planner's JSON response, handling markdown fences."""
    content = (content or "").strip()
    fence_match = re.search(r"```(?:json)?\s*\n?(.*?)\n?\s*```", content, re.DOTALL)
    if fence_match:
        content = fence_match.group(1).strip()

    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        start = content.find("{")
        end = content.rfind("}")
        if start != -1 and end != -1:
            try:
                data = json.loads(content[start : end + 1])
            except json.JSONDecodeError:
                logger.warning("Failed to parse planner JSON: %s", content[:200])
                return []
        else:
            return []

    if isinstance(data, dict):
        sub_topics = data.get("sub_topics", [])
    elif isinstance(data, list):
        sub_topics = data
    else:
        return []

    normalized = []
    for item in sub_topics:
        if isinstance(item, dict) and item.get("topic"):
            normalized.append(
                {
                    "topic": str(item["topic"])[:500],
                    "rationale": str(item.get("rationale", ""))[:500],
                }
            )
        elif isinstance(item, str):
            normalized.append({"topic": item[:500], "rationale": ""})
    return normalized


async def supervisor_node(state: ResearchState) -> Dict[str, Any]:
    """Routing anchor for the fan-out; surfaces planner errors cleanly."""
    plan = state.get("plan", [])
    if not plan:
        raw = state.get("planner_raw_response", "")
        reason = state.get("research_error") or "Planner returned no sub-topics."
        logger.error(
            "Supervisor: skipping sub-agents — no plan to dispatch. reason=%r raw=%r",
            reason,
            raw,
        )
        return {"research_error": reason}
    return {}


def supervisor_route(state: ResearchState) -> List[Send]:
    """Fan out to N parallel sub-agents via LangGraph Send API."""
    plan = state.get("plan", [])
    if not plan:
        return [Send("writer_node", state)]

    return [
        Send(
            "subagent_node",
            {
                "brief": state["brief"],
                "user_id": state["user_id"],
                "research_session_id": state["research_session_id"],
                "budget": state.get("budget") or {},
                "_sub_topic": sub["topic"],
            },
        )
        for sub in plan
    ]


async def subagent_node(state: Dict[str, Any]) -> Dict[str, Any]:
    """Execute a single research sub-agent for one sub-topic."""
    sub_topic = state.get("_sub_topic", "")
    brief = state["brief"]
    user_id = state["user_id"]
    research_session_id = state["research_session_id"]
    budget = state.get("budget") or {}
    max_tool_calls = budget.get(
        "max_tool_calls_per_subagent", DEFAULT_MAX_TOOL_CALLS_PER_SUBAGENT
    )

    from app.db.database import async_session

    async with async_session() as db_session:
        try:
            result = await run_subagent(
                sub_topic=sub_topic,
                brief=brief,
                user_id=user_id,
                db_session=db_session,
                research_session_id=research_session_id,
                max_tool_calls=max_tool_calls,
            )
        except Exception as e:
            logger.error("Sub-agent for '%s' crashed: %s", sub_topic, e)
            result = {
                "sub_topic": sub_topic,
                "saved_doc_ids": [],
                "findings_summary": f"Sub-agent crashed: {e}",
                "tool_calls_used": 0,
            }

    return {"subagent_results": [result]}


async def coverage_critic_node(state: ResearchState) -> Dict[str, Any]:
    """Judge whether the findings adequately cover the brief."""
    brief = state["brief"]
    findings = state.get("subagent_results", [])
    critic_loops = state.get("critic_loops", 0)

    findings_text = "\n\n".join(
        f"Sub-topic: {f.get('sub_topic', '?')}\n"
        f"Saved docs: {len(f.get('saved_doc_ids', []))}\n"
        f"Summary: {f.get('findings_summary', '')}"
        for f in findings
    )

    llm = _create_llm(
        temperature=0.2,
        max_output_tokens=2048,
        model_override=state.get("model_override"),
        thinking_level_override=state.get("thinking_level_override"),
    )

    prompt_obj = get_prompt(PromptType.CHAT_RESEARCH_COVERAGE_CRITIC.value)
    if not prompt_obj:
        raise ValueError(
            f"Missing prompt: {PromptType.CHAT_RESEARCH_COVERAGE_CRITIC.value}. "
            "Add it to backend/agent/prompts/research.yaml"
        )
    system_text = prompt_obj.system_prompt
    user_text = prompt_obj.user_prompt.format(brief=brief, findings=findings_text)

    coverage_complete = True
    try:
        response = await llm.ainvoke(
            [
                {"role": "system", "content": system_text},
                {"role": "user", "content": user_text},
            ]
        )
        content = _extract_text(response.content)
        data = _parse_json_obj(content)
        coverage_complete = bool(data.get("coverage_complete", True))
        logger.info(
            "Coverage critic: complete=%s, rationale=%s",
            coverage_complete,
            str(data.get("rationale", ""))[:100],
        )
    except Exception as e:
        logger.error("Coverage critic LLM call failed: %s", e)

    return {
        "coverage_complete": coverage_complete,
        "critic_loops": critic_loops + 1,
    }


def _parse_json_obj(content: str) -> dict:
    """Parse JSON from LLM response, handling markdown fences."""
    content = (content or "").strip()
    fence_match = re.search(r"```(?:json)?\s*\n?(.*?)\n?\s*```", content, re.DOTALL)
    if fence_match:
        content = fence_match.group(1).strip()
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        start = content.find("{")
        end = content.rfind("}")
        if start != -1 and end != -1:
            try:
                return json.loads(content[start : end + 1])
            except json.JSONDecodeError:
                pass
    return {}


def route_after_critic(state: ResearchState) -> str:
    """If coverage incomplete and we have a budget for another loop, go back to supervisor."""
    budget = state.get("budget") or {}
    max_loops = budget.get("max_critic_loops", DEFAULT_MAX_CRITIC_LOOPS)
    if not state.get("coverage_complete") and state.get("critic_loops", 0) <= max_loops:
        return "supervisor_node"
    return "writer_node"


async def writer_node(state: ResearchState) -> Dict[str, Any]:
    """Synthesize the final response with citations using the research reasoning model (Neon)."""
    brief = state["brief"]
    findings = state.get("subagent_results", [])
    research_error = state.get("research_error")

    if research_error and not findings:
        logger.error("Writer: bypassing LLM because research_error=%r", research_error)
        final_response = (
            "I couldn't complete the research for this question.\n\n"
            f"**Reason:** {research_error}\n\n"
            "Please try rephrasing your question or try again in a moment."
        )
        return {"final_response": final_response, "saved_doc_ids": []}

    all_doc_ids: List[int] = []
    for f in findings:
        all_doc_ids.extend(f.get("saved_doc_ids", []))

    citation_map = ""
    if all_doc_ids:
        from app.db.database import async_session

        async with async_session() as db_session:
            sql = text("SELECT id, title, url FROM document WHERE id = ANY(:ids)")
            result = await db_session.execute(sql, {"ids": all_doc_ids})
            doc_rows = list(result.mappings().all())

        doc_by_id = {r["id"]: r for r in doc_rows}
        ordered = [doc_by_id[did] for did in all_doc_ids if did in doc_by_id]
        citation_lines = []
        for i, r in enumerate(ordered, 1):
            title = r.get("title") or "Untitled"
            url = r.get("url") or ""
            citation_lines.append(f"[{i}] {title} — {url}")
        citation_map = "\n".join(citation_lines)

    findings_parts = []
    for f in findings:
        part = f"### Sub-topic: {f.get('sub_topic', '?')}\n"
        part += f"**Summary:** {f.get('findings_summary', '')}\n"
        for ec in f.get("extracted_contents", []):
            url = ec.get("url", "")
            content = ec.get("content", "")[:1500]
            if content:
                part += f"\n**Source content ({url}):**\n{content}\n"
        findings_parts.append(part)
    findings_text = "\n\n---\n\n".join(findings_parts)

    cfg = get_agent_config()
    writer_tokens = int((cfg.research or {}).get("writer_max_output_tokens", 8192))

    llm = _create_llm(
        temperature=0.4,
        max_output_tokens=writer_tokens,
        model_override=state.get("model_override"),
        thinking_level_override=state.get("thinking_level_override"),
    )

    prompt_obj = get_prompt(PromptType.CHAT_RESEARCH_WRITER.value)
    if not prompt_obj:
        raise ValueError(
            f"Missing prompt: {PromptType.CHAT_RESEARCH_WRITER.value}. "
            "Add it to backend/agent/prompts/research.yaml"
        )
    system_text = prompt_obj.system_prompt
    user_text = prompt_obj.user_prompt.format(
        brief=brief, citation_map=citation_map or "(no sources saved)", findings=findings_text
    )

    try:
        response = await llm.ainvoke(
            [
                {"role": "system", "content": system_text},
                {"role": "user", "content": user_text},
            ]
        )
        final_response = _extract_text(response.content) or "Research completed but no response generated."
    except Exception as e:
        logger.error("Writer LLM call failed: %s", e)
        final_response = (
            f"Research completed but the writer failed: {e}. "
            f"Saved {len(all_doc_ids)} documents."
        )

    logger.info(
        "Writer produced %d chars, citing %d saved documents",
        len(final_response),
        len(all_doc_ids),
    )

    return {
        "final_response": final_response,
        "saved_doc_ids": all_doc_ids,
    }


# ----------------------------------------------------------------------
# Graph builder
# ----------------------------------------------------------------------


def build_research_multiagent_graph(checkpointer=None):
    """Build the research multi-agent LangGraph."""
    graph = StateGraph(ResearchState)

    graph.add_node("planner_node", planner_node)
    graph.add_node("supervisor_node", supervisor_node)
    graph.add_node("subagent_node", subagent_node)
    graph.add_node("coverage_critic_node", coverage_critic_node)
    graph.add_node("writer_node", writer_node)

    graph.add_edge(START, "planner_node")
    graph.add_edge("planner_node", "supervisor_node")
    graph.add_conditional_edges(
        "supervisor_node",
        supervisor_route,
        ["subagent_node", "writer_node"],
    )
    graph.add_edge("subagent_node", "coverage_critic_node")
    graph.add_conditional_edges(
        "coverage_critic_node",
        route_after_critic,
        {"supervisor_node": "supervisor_node", "writer_node": "writer_node"},
    )
    graph.add_edge("writer_node", END)

    return graph.compile(checkpointer=checkpointer)

"""
YAML-backed configuration loader for agent initialization and model selection.

Reads ``backend/agent/agent_config.yaml`` and automatically reloads if the file
changes on disk (mtime-checked), so model options, defaults, thinking levels,
memory backends, middleware, and tool toggles can be updated without code edits.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml
from langchain_google_genai import ChatGoogleGenerativeAI

from app.core.config import settings
from app.utils.logging import get_logger

logger = get_logger(__name__)

_CONFIG_PATH = Path(__file__).resolve().parent.parent.parent / "agent" / "agent_config.yaml"

VALID_THINKING_LEVELS = ("minimal", "low", "medium", "high", "xhigh")

_cached_config: Optional["AgentAppConfig"] = None
_cached_mtime: Optional[float] = None


@dataclass(frozen=True)
class ModelSpec:
    id: str
    label: str
    short_label: str
    description: str
    model_id: str
    env_var: Optional[str] = None
    selectable: bool = True
    default_thinking_level: Optional[str] = None
    thinking_levels: tuple[str, ...] = ()
    temperature: float = 0.2
    max_output_tokens: int = 8192

    def resolved_model_id(self) -> str:
        """Resolve the actual API model ID, honoring env_var override if set."""
        raw = self.model_id
        if self.env_var:
            env_val = os.getenv(self.env_var)
            if env_val and env_val.strip():
                raw = env_val.strip()
        return raw.removeprefix("models/")

    def resolve_thinking_level(self, requested: Optional[str]) -> Optional[str]:
        """Validate a requested thinking level against this model's allowed values."""
        if not self.thinking_levels:
            return None
        if requested:
            norm = requested.strip().lower()
            if norm in self.thinking_levels:
                return norm
            logger.warning(
                "Requested thinking_level=%r not supported by model %r (allowed=%s); "
                "falling back to default %r",
                requested,
                self.id,
                self.thinking_levels,
                self.default_thinking_level,
            )
        return self.default_thinking_level


@dataclass(frozen=True)
class DefaultsConfig:
    chat_model: str = "hydrogen"
    chat_thinking_level: str = "medium"
    research_model: str = "neon"
    research_thinking_level: str = "high"
    research_subagent_model: str = "hydrogen"
    research_subagent_thinking_level: str = "low"
    newsletter_model: str = "neon"
    newsletter_thinking_level: str = "high"
    summarizer_model: str = "flash-lite"
    fallback_model: str = "flash"


@dataclass(frozen=True)
class AgentAppConfig:
    defaults: DefaultsConfig
    models: Dict[str, ModelSpec]
    model_order: tuple[str, ...]
    memory: Dict[str, Any] = field(default_factory=dict)
    middleware: Dict[str, Any] = field(default_factory=dict)
    tools: Dict[str, bool] = field(default_factory=dict)
    research: Dict[str, Any] = field(default_factory=dict)

    def get_model(self, key_or_model_id: Optional[str], fallback_key: Optional[str] = None) -> ModelSpec:
        """Look up a model by its YAML id (e.g. 'hydrogen') or raw model_id (e.g. 'gemini-4-hydrogen')."""
        if key_or_model_id:
            norm = key_or_model_id.strip()
            if norm in self.models:
                return self.models[norm]
            # Also match by resolved API model_id for direct callers
            stripped = norm.removeprefix("models/")
            for spec in self.models.values():
                if spec.model_id.removeprefix("models/") == stripped or spec.resolved_model_id() == stripped:
                    return spec
            logger.warning(
                "Unknown model %r requested; falling back to %r",
                key_or_model_id,
                fallback_key or self.defaults.chat_model,
            )
        key = fallback_key or self.defaults.chat_model
        if key in self.models:
            return self.models[key]
        return next(iter(self.models.values()))

    def selectable_models(self) -> List[ModelSpec]:
        return [self.models[mid] for mid in self.model_order if self.models[mid].selectable]

    def to_public_dict(self) -> Dict[str, Any]:
        """Serialize safe UI-facing configuration for GET /api/v1/chat/config."""
        default_chat = self.get_model(self.defaults.chat_model)
        default_research = self.get_model(self.defaults.research_model)
        return {
            "default_model": default_chat.id,
            "default_thinking_level": default_chat.resolve_thinking_level(
                self.defaults.chat_thinking_level
            ),
            "research_model": default_research.id,
            "research_thinking_level": default_research.resolve_thinking_level(
                self.defaults.research_thinking_level
            ),
            "models": [
                {
                    "id": m.id,
                    "label": m.label,
                    "short_label": m.short_label,
                    "description": m.description,
                    "model_id": m.resolved_model_id(),
                    "thinking_levels": list(m.thinking_levels),
                    "default_thinking_level": m.default_thinking_level,
                }
                for m in self.selectable_models()
            ],
        }


def _parse_config(raw: Dict[str, Any]) -> AgentAppConfig:
    defaults_raw = raw.get("defaults") or {}
    defaults = DefaultsConfig(
        chat_model=str(defaults_raw.get("chat_model", "hydrogen")),
        chat_thinking_level=str(defaults_raw.get("chat_thinking_level", "medium")),
        research_model=str(defaults_raw.get("research_model", "neon")),
        research_thinking_level=str(defaults_raw.get("research_thinking_level", "high")),
        research_subagent_model=str(defaults_raw.get("research_subagent_model", "hydrogen")),
        research_subagent_thinking_level=str(defaults_raw.get("research_subagent_thinking_level", "low")),
        newsletter_model=str(defaults_raw.get("newsletter_model", "neon")),
        newsletter_thinking_level=str(defaults_raw.get("newsletter_thinking_level", "high")),
        summarizer_model=str(defaults_raw.get("summarizer_model", "flash-lite")),
        fallback_model=str(defaults_raw.get("fallback_model", "flash")),
    )

    models: Dict[str, ModelSpec] = {}
    order: List[str] = []
    for entry in raw.get("models") or []:
        mid = str(entry["id"])
        levels = tuple(
            str(lvl).lower()
            for lvl in (entry.get("thinking_levels") or [])
            if str(lvl).lower() in VALID_THINKING_LEVELS
        )
        default_lvl = entry.get("default_thinking_level")
        if default_lvl is not None:
            default_lvl = str(default_lvl).lower()
            if levels and default_lvl not in levels:
                default_lvl = levels[0]
        spec = ModelSpec(
            id=mid,
            label=str(entry.get("label", mid)),
            short_label=str(entry.get("short_label", entry.get("label", mid))),
            description=str(entry.get("description", "")),
            model_id=str(entry["model_id"]),
            env_var=entry.get("env_var"),
            selectable=bool(entry.get("selectable", True)),
            default_thinking_level=default_lvl,
            thinking_levels=levels,
            temperature=float(entry.get("temperature", 0.2)),
            max_output_tokens=int(entry.get("max_output_tokens", 8192)),
        )
        models[mid] = spec
        order.append(mid)

    if not models:
        raise ValueError("agent_config.yaml must define at least one model under 'models:'")

    agent_raw = raw.get("agent") or {}
    return AgentAppConfig(
        defaults=defaults,
        models=models,
        model_order=tuple(order),
        memory=dict(agent_raw.get("memory") or {}),
        middleware=dict(agent_raw.get("middleware") or {}),
        tools={k: bool(v) for k, v in (agent_raw.get("tools") or {}).items()},
        research=dict(agent_raw.get("research") or {}),
    )


def get_agent_config(config_path: Optional[Path] = None) -> AgentAppConfig:
    """
    Load and cache ``agent_config.yaml``, auto-reloading when the file's mtime changes.
    """
    global _cached_config, _cached_mtime
    path = config_path or _CONFIG_PATH
    mtime = path.stat().st_mtime

    if config_path is None and _cached_config is not None and _cached_mtime == mtime:
        return _cached_config

    with open(path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    parsed = _parse_config(raw)
    if config_path is None:
        _cached_config = parsed
        _cached_mtime = mtime
    logger.info(
        "Loaded agent config from %s (default=%s/%s, research=%s/%s, models=%s)",
        path.name,
        parsed.defaults.chat_model,
        parsed.defaults.chat_thinking_level,
        parsed.defaults.research_model,
        parsed.defaults.research_thinking_level,
        list(parsed.model_order),
    )
    return parsed


def reload_agent_config() -> AgentAppConfig:
    """Force a fresh read of ``agent_config.yaml``."""
    global _cached_config, _cached_mtime
    _cached_config = None
    _cached_mtime = None
    return get_agent_config()


def build_chat_model(
    model_key: Optional[str] = None,
    thinking_level: Optional[str] = None,
    *,
    role: str = "chat",
    temperature: Optional[float] = None,
    max_output_tokens: Optional[int] = None,
    callbacks: Optional[List[Any]] = None,
    config: Optional[AgentAppConfig] = None,
) -> tuple[ChatGoogleGenerativeAI, ModelSpec, Optional[str]]:
    """
    Instantiate a ``ChatGoogleGenerativeAI`` from ``agent_config.yaml``.

    Args:
        model_key: Optional user-selected model id (e.g. ``'hydrogen'``, ``'neon'``).
        thinking_level: Optional user-selected thinking level (e.g. ``'low'``, ``'medium'``, ``'high'``).
        role: Default role when ``model_key`` is omitted:
            ``'chat'``, ``'research'``, ``'research_subagent'``, ``'summarizer'``, or ``'fallback'``.
    Returns:
        ``(llm, resolved_spec, resolved_thinking_level)``
    """
    cfg = config or get_agent_config()

    role_defaults = {
        "chat": (cfg.defaults.chat_model, cfg.defaults.chat_thinking_level),
        "research": (cfg.defaults.research_model, cfg.defaults.research_thinking_level),
        "research_subagent": (
            cfg.defaults.research_subagent_model,
            cfg.defaults.research_subagent_thinking_level,
        ),
        "newsletter": (
            cfg.defaults.newsletter_model,
            cfg.defaults.newsletter_thinking_level,
        ),
        "summarizer": (cfg.defaults.summarizer_model, None),
        "fallback": (cfg.defaults.fallback_model, None),
    }
    default_model_key, default_role_thinking = role_defaults.get(
        role, (cfg.defaults.chat_model, cfg.defaults.chat_thinking_level)
    )

    spec = cfg.get_model(model_key, fallback_key=default_model_key)

    # When the caller picked a specific model without a thinking_level, use that
    # model's own default; when using the role default, honor the role's default.
    effective_requested_thinking = (
        thinking_level
        if thinking_level is not None
        else (spec.default_thinking_level if model_key else default_role_thinking)
    )
    resolved_thinking = spec.resolve_thinking_level(effective_requested_thinking)

    kwargs: Dict[str, Any] = {
        "model": spec.resolved_model_id(),
        "google_api_key": settings.GOOGLE_API_KEY,
        "temperature": spec.temperature if temperature is None else temperature,
        "max_output_tokens": (
            spec.max_output_tokens if max_output_tokens is None else max_output_tokens
        ),
    }
    if resolved_thinking:
        kwargs["thinking_level"] = resolved_thinking
    if callbacks:
        kwargs["callbacks"] = callbacks

    llm = ChatGoogleGenerativeAI(**kwargs)
    return llm, spec, resolved_thinking

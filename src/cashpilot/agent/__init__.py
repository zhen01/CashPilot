"""AI agent layer: proposes cited Requirements using read-only tools only."""

from __future__ import annotations

import os
from typing import Any

from ..contracts import Agent
from .connection import SUPPORTED_MODELS, ConnectionResult, classify_error, test_connection
from .llm_agent import LLMAgent
from .replay_agent import ReplayAgent
from .tools import TOOL_SCHEMAS, ToolDispatcher

__all__ = ["ConnectionResult", "LLMAgent", "ReplayAgent", "SUPPORTED_MODELS", "TOOL_SCHEMAS", "ToolDispatcher",
           "build_agent", "classify_error", "test_connection"]


def build_agent(client: Any | None = None, *, api_key: str | None = None, model: str | None = None,
                allow_env: bool = True) -> Agent:
    """Pick the agent.

    - `client` injected: LLM agent using it.
    - `api_key` given: LLM agent on a client built from that key only (OPENAI_API_KEY is never read).
    - otherwise, with `allow_env=True`: LLM agent if OPENAI_API_KEY is set; else the offline replay agent.
    - `allow_env=False` and no key/client: always the replay agent.

    The LLM agent falls back to replay (reported as mode "replay" with a warning) if the LLM fails.
    """
    key = api_key.strip() if isinstance(api_key, str) else ""
    if client is not None or key:
        return LLMAgent(client=client, model=model, api_key=key or None, fallback=ReplayAgent())
    if allow_env and os.environ.get("OPENAI_API_KEY"):
        return LLMAgent(model=model, fallback=ReplayAgent())
    return ReplayAgent()

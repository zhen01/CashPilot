"""AI agent layer: proposes cited Requirements using read-only tools only."""

from __future__ import annotations

import os
from typing import Any

from ..contracts import Agent
from .llm_agent import LLMAgent
from .replay_agent import ReplayAgent
from .tools import TOOL_SCHEMAS, ToolDispatcher

__all__ = ["LLMAgent", "ReplayAgent", "TOOL_SCHEMAS", "ToolDispatcher", "build_agent"]


def build_agent(client: Any | None = None) -> Agent:
    """LLM agent when OPENAI_API_KEY is set (or a client is injected), else the offline replay agent.

    The LLM agent falls back to replay (reported as mode "replay" with a warning) if the LLM fails.
    """
    if client is not None or os.environ.get("OPENAI_API_KEY"):
        return LLMAgent(client=client, fallback=ReplayAgent())
    return ReplayAgent()

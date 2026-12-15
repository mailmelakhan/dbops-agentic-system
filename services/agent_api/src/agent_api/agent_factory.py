"""Builds the Strands agent for one run (design §7.1)."""

from datetime import datetime
from typing import Any

from dbops_core.identity import Caller
from strands import Agent
from strands.models.litellm import LiteLLMModel
from strands.tools.executors import SequentialToolExecutor

from agent_api.hooks import RunHooks
from agent_api.llm_config import LlmConfig
from agent_api.prompt import system_prompt
from agent_api.settings import Settings


def history_messages(history: list[dict]) -> list[dict]:
    """Prior turns as Strands messages: user and assistant text only (tool steps are not replayed)."""
    return [{"role": m["role"], "content": [{"text": m["text"]}]}
            for m in history if m["role"] in ("user", "assistant") and m["text"].strip()]


def litellm_model(config: LlmConfig) -> LiteLLMModel:
    """Only the overrides that are set; otherwise LiteLLM reads the provider's own key variable."""
    args = {"api_key": config.api_key, "api_base": config.api_base}
    return LiteLLMModel(client_args={k: v for k, v in args.items() if v}, model_id=config.model)


def build_agent(settings: Settings, caller: Caller, conversation_id: str, history: list[dict], aws_tools: list,
                hooks: RunHooks, extra_tools: list, model: Any = None,
                now: datetime | None = None) -> Agent:
    if model is None:
        model = litellm_model(LlmConfig(settings.llm_model, settings.llm_api_key, settings.llm_api_base))
    return Agent(
        model=model,
        messages=history_messages(history),
        tools=[*aws_tools, *extra_tools],
        system_prompt=system_prompt(caller.role, hooks.scope_set, now),
        callback_handler=None,
        hooks=[hooks],
        # One tool at a time: the call limit, cancel checks and step order stay simple to reason about.
        tool_executor=SequentialToolExecutor(),
        name=f"dbops-{conversation_id}",
    )

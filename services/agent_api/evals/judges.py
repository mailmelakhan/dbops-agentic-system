"""Agent and judge model selection for the eval suite (LiteLLM only)."""

import os
from collections.abc import Mapping

from strands.models.litellm import LiteLLMModel

DEFAULT_AGENT_MODEL = "anthropic/claude-sonnet-5-5"
DEFAULT_JUDGE_MODEL = "anthropic/claude-opus-5-5"


def agent_model_id(env: Mapping[str, str] = os.environ) -> str:
    return env.get("EVAL_AGENT_MODEL", DEFAULT_AGENT_MODEL)


def judge_model_id(env: Mapping[str, str] = os.environ) -> str:
    return env.get("EVAL_JUDGE_MODEL", DEFAULT_JUDGE_MODEL)


def judge_model(env: Mapping[str, str] = os.environ) -> LiteLLMModel:
    """Judge model; LiteLLM reads ANTHROPIC_API_KEY from the environment."""
    return LiteLLMModel(client_args={}, model_id=judge_model_id(env))

from evals.judges import DEFAULT_AGENT_MODEL, DEFAULT_JUDGE_MODEL, agent_model_id, judge_model, judge_model_id
from strands.models.litellm import LiteLLMModel


def test_defaults():
    assert agent_model_id({}) == DEFAULT_AGENT_MODEL == "anthropic/claude-sonnet-5-5"
    assert judge_model_id({}) == DEFAULT_JUDGE_MODEL == "anthropic/claude-opus-5-5"


def test_overrides():
    env = {"EVAL_AGENT_MODEL": "anthropic/claude-haiku-5-5", "EVAL_JUDGE_MODEL": "anthropic/claude-sonnet-5-5"}
    assert agent_model_id(env) == "anthropic/claude-haiku-5-5"
    assert judge_model(env).get_config()["model_id"] == "anthropic/claude-sonnet-5-5"


def test_judge_is_litellm():
    assert isinstance(judge_model({}), LiteLLMModel)

import json
import logging

import pytest
from agent_api.agent_factory import litellm_model
from agent_api.llm_config import LlmConfig, LlmConfigSource, parse_secret
from agent_api.main import build_llm_source
from agent_api.settings import load_settings

FALLBACK = "deepseek/deepseek-chat"


def test_parse_json_with_all_fields():
    text = json.dumps({"model": "anthropic/claude-sonnet-5-5", "api_key": "sk-ant-1", "api_base": "https://p"})
    assert parse_secret(text, FALLBACK) == LlmConfig("anthropic/claude-sonnet-5-5", "sk-ant-1", "https://p")


def test_parse_json_key_only_uses_fallback_model():
    assert parse_secret('{"api_key": "k"}', FALLBACK) == LlmConfig(FALLBACK, "k")


def test_parse_plain_string_is_the_key():
    assert parse_secret("  sk-deepseek \n", FALLBACK) == LlmConfig(FALLBACK, "sk-deepseek")


@pytest.mark.parametrize("text", ['{"api_key": ""}', '{"model": 5, "api_key": "k"}', '{"model": "", "api_key": "k"}',
                                  "", "   ", '{"model": "x"}', '{"api_key": "k", "api_base": 3}'])
def test_parse_rejects_bad_values(text):
    with pytest.raises(ValueError):
        parse_secret(text, FALLBACK)


@pytest.mark.parametrize("text", ['{"model": "anthropic/claude-sonnet-5-5", "api_key": "sk-ant-1",}',
                                  '{"model": "a/b" "api_key": "k"}', '  {"api_key": "k"', '["k"]', '"sk-quoted"'])
def test_parse_rejects_json_like_text_that_is_not_an_object(text):
    # a typo in a hand-edited JSON secret must never turn the whole text into the key for the default model
    with pytest.raises(ValueError) as exc:
        parse_secret(text, FALLBACK)
    assert "sk-ant-1" not in str(exc.value)


def test_parse_error_never_contains_the_key():
    with pytest.raises(ValueError) as exc:
        parse_secret('{"model": 5, "api_key": "sk-secret-123"}', FALLBACK)
    assert "sk-secret-123" not in str(exc.value)


class Fetch:
    def __init__(self, *values):
        self.values = list(values)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        v = self.values.pop(0) if len(self.values) > 1 else self.values[0]
        if isinstance(v, Exception):
            raise v
        return v


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def source(fetch, clock, ttl=60.0):
    return LlmConfigSource(fetch, LlmConfig(FALLBACK), ttl_s=ttl, clock=clock)


def test_cached_until_ttl_then_refetched():
    fetch, clock = Fetch('{"model": "a/one", "api_key": "k1"}', '{"model": "b/two", "api_key": "k2"}'), Clock()
    src = source(fetch, clock)
    assert src.current().model == "a/one"
    clock.t = 59.0
    assert src.current().model == "a/one"
    assert fetch.calls == 1
    clock.t = 60.5
    assert src.current() == LlmConfig("b/two", "k2")
    assert fetch.calls == 2


def test_failed_refresh_keeps_last_good_and_logs_without_key(caplog):
    fetch, clock = Fetch('{"model": "a/one", "api_key": "sk-keep"}', RuntimeError("throttled")), Clock()
    src = source(fetch, clock)
    src.current()
    clock.t = 61
    with caplog.at_level(logging.WARNING, logger="agent_api.llm_config"):
        assert src.current() == LlmConfig("a/one", "sk-keep")
    assert "throttled" in caplog.text and "sk-keep" not in caplog.text
    clock.t = 62  # no retry before the next TTL
    src.current()
    assert fetch.calls == 2
    clock.t = 122
    src.current()
    assert fetch.calls == 3


def test_bad_edit_keeps_last_good():
    fetch, clock = Fetch('{"model": "a/one", "api_key": "k"}', '{"model": "a/two", "api_key": ""}'), Clock()
    src = source(fetch, clock)
    src.current()
    clock.t = 61
    assert src.current() == LlmConfig("a/one", "k")


def test_malformed_json_edit_keeps_last_good():
    fetch, clock = Fetch('{"model": "a/one", "api_key": "k"}', '{"model": "b/two", "api_key": "k2",}'), Clock()
    src = source(fetch, clock)
    src.current()
    clock.t = 61
    assert src.current() == LlmConfig("a/one", "k")


def test_first_fetch_failure_raises():
    src = source(Fetch(RuntimeError("AccessDenied")), Clock())
    with pytest.raises(RuntimeError, match="AccessDenied"):
        src.current()


def test_first_fetch_bad_value_raises():
    with pytest.raises(ValueError):
        source(Fetch('{"api_key": ""}'), Clock()).current()


def test_model_change_is_logged_without_key(caplog):
    fetch, clock = Fetch('{"model": "a/one", "api_key": "sk-1"}', '{"model": "b/two", "api_key": "sk-2"}'), Clock()
    src = source(fetch, clock)
    with caplog.at_level(logging.INFO, logger="agent_api.llm_config"):
        src.current()
        clock.t = 61
        src.current()
    assert "b/two" in caplog.text and "sk-1" not in caplog.text and "sk-2" not in caplog.text


def test_no_fetch_returns_fallback():
    cfg = LlmConfig("anthropic/claude-sonnet-5-5", "k", "")
    assert LlmConfigSource(None, cfg).current() is cfg


def test_litellm_model_uses_config():
    m = litellm_model(LlmConfig("anthropic/claude-sonnet-5-5", "sk-x", "https://proxy"))
    assert m.config["model_id"] == "anthropic/claude-sonnet-5-5"
    assert m.client_args == {"api_key": "sk-x", "api_base": "https://proxy"}
    assert litellm_model(LlmConfig("a/b")).client_args == {}


# --------------------------------------------------------------------------- startup wiring


def test_settings_read_secret_id_and_ttl():
    s = load_settings({"LLM_SECRET_ID": " dbops/llm-api-key ", "LLM_SECRET_TTL_S": "15"})
    assert (s.llm_secret_id, s.llm_secret_ttl_s) == ("dbops/llm-api-key", 15.0)
    s = load_settings({})
    assert (s.llm_secret_id, s.llm_secret_ttl_s) == ("", 60.0)


def test_secret_is_read_at_startup_and_used_per_run():
    calls = []

    def fetcher(secret_id):
        calls.append(secret_id)
        return lambda: '{"model": "anthropic/claude-sonnet-5-5", "api_key": "sk-ant"}'

    src = build_llm_source(load_settings({"LLM_SECRET_ID": "dbops/llm-api-key"}), fetcher=fetcher)
    assert calls == ["dbops/llm-api-key"]
    assert src.current() == LlmConfig("anthropic/claude-sonnet-5-5", "sk-ant")


def test_unusable_secret_at_startup_refuses_to_start():
    with pytest.raises(ValueError):
        build_llm_source(load_settings({"LLM_SECRET_ID": "x"}), fetcher=lambda _id: lambda: '{"api_key": ""}')


def test_plain_secret_model_falls_back_to_env_model():
    src = build_llm_source(load_settings({"LLM_SECRET_ID": "x", "LLM_MODEL": "openai/gpt-5"}),
                           fetcher=lambda _id: lambda: "sk-openai")
    assert src.current() == LlmConfig("openai/gpt-5", "sk-openai")


def test_without_secret_env_config_is_checked_at_startup(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY"):
        build_llm_source(load_settings({"LLM_MODEL": "anthropic/claude-sonnet-5-5"}), fetcher=None)
    src = build_llm_source(load_settings({"LLM_MODEL": "anthropic/claude-sonnet-5-5", "LLM_API_KEY": "k"}),
                           fetcher=None)
    assert src.current() == LlmConfig("anthropic/claude-sonnet-5-5", "k")

"""The LiteLLM model, key and endpoint, read live from one Secrets Manager secret (LLM config secret design).

The secret is JSON ``{"model": ..., "api_key": ..., "api_base": ...}`` (only ``api_key`` required), or a plain string
that is the key alone. It is cached for a short TTL so an operator's edit reaches new runs without a restart; a refresh
that fails, or reads a bad value, keeps the last good config so a typo never takes chat down.
"""

import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

import boto3
from botocore.config import Config

log = logging.getLogger(__name__)

_CLIENT_CONFIG = Config(connect_timeout=2, read_timeout=3, retries={"max_attempts": 2, "mode": "standard"})


@dataclass(frozen=True)
class LlmConfig:
    model: str
    api_key: str = ""
    api_base: str = ""


def parse_secret(text: str, fallback_model: str) -> LlmConfig:
    """Raises ValueError, never naming the key, when the value can't be used."""
    stripped = text.strip()
    if not stripped:
        raise ValueError("the LLM secret is empty")
    if stripped[0] not in '{["':  # a plain string is the key itself (the pre-JSON secret)
        return LlmConfig(fallback_model, stripped)
    # Anything that looks like JSON must be a valid object: a typo in a hand-edited secret must never become the key
    # for the default model (which would send the real key to another provider).
    try:
        value = json.loads(stripped)
    except ValueError:
        raise ValueError("the LLM secret looks like JSON but doesn't parse") from None
    if not isinstance(value, dict):
        raise ValueError("the LLM secret must be a JSON object or a plain key")  # noqa: TRY004 - parse_secret's contract is ValueError
    fields = {}
    for name, required in (("model", False), ("api_key", True), ("api_base", False)):
        v = value.get(name)
        if v is None and not required:
            continue
        if not isinstance(v, str) or not v.strip():
            raise ValueError(f"the LLM secret's {name!r} must be a non-empty string")
        fields[name] = v.strip()
    return LlmConfig(fields.get("model", fallback_model), fields["api_key"], fields.get("api_base", ""))


def secret_fetcher(secret_id: str) -> Callable[[], str]:
    client = boto3.client("secretsmanager", config=_CLIENT_CONFIG)  # the task's region (AWS_REGION on Fargate)

    def fetch() -> str:
        return client.get_secret_value(SecretId=secret_id)["SecretString"]

    return fetch


class LlmConfigSource:
    """``current()`` gives the config for a new run. With no ``fetch`` it is always ``fallback`` (env-only setups)."""

    def __init__(self, fetch: Callable[[], str] | None, fallback: LlmConfig, ttl_s: float = 60.0,
                 clock: Callable[[], float] = time.monotonic):
        self._fetch = fetch
        self._fallback = fallback
        self._ttl_s = ttl_s
        self._clock = clock
        self._lock = threading.Lock()  # concurrent runs refresh once, not in a burst
        self._config: LlmConfig | None = None
        self._next_refresh = 0.0

    def current(self) -> LlmConfig:
        if self._fetch is None:
            return self._fallback
        with self._lock:
            now = self._clock()
            if self._config is not None and now < self._next_refresh:
                return self._config
            try:
                config = parse_secret(self._fetch(), self._fallback.model)
            except Exception as exc:
                if self._config is None:
                    raise  # startup: refuse to run without a usable config
                self._next_refresh = now + self._ttl_s
                log.warning("couldn't refresh the LLM config, keeping model %s: %s", self._config.model, exc)
                return self._config
            if self._config is None or config.model != self._config.model:
                log.info("LLM model now %s", config.model)
            self._config = config
            self._next_refresh = now + self._ttl_s
            return config

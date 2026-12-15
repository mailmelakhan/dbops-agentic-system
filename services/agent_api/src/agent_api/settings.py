from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from dbops_core.auth import AuthConfig
from dbops_core.db import database_url_from_env

DEFAULT_MCP_TOOL_ALLOWLIST = (
    "call_aws,aws___call_aws,search_documentation,aws___search_documentation,"
    "read_documentation,aws___read_documentation"
)


def _csv(value: str) -> tuple[str, ...]:
    return tuple(p.strip() for p in value.split(",") if p.strip())


@dataclass(frozen=True)
class Settings:
    database_url: str
    llm_model: str
    llm_api_key: str
    llm_api_base: str
    llm_secret_id: str
    llm_secret_ttl_s: float
    scope_tag_key: str
    scope_tag_value: str
    aws_regions: tuple[str, ...]
    aws_mcp_endpoint: str
    aws_mcp_mode: str
    mcp_tool_allowlist: tuple[str, ...]
    health_url: str
    users_file: Path
    service_token: str
    run_max_tool_calls: int
    run_timeout_s: float
    prices_file: Path
    auth: AuthConfig


def load_settings(env: Mapping[str, str]) -> Settings:
    auth = AuthConfig.from_env(env)
    if auth.mode == "cognito" and not auth.internal_token:
        raise RuntimeError("AUTH_MODE=cognito requires DBOPS_INTERNAL_TOKEN")
    return Settings(
        database_url=database_url_from_env(env, required=False),
        # A LiteLLM model string: <provider>/<model>. The provider's key comes from its usual variable
        # (DEEPSEEK_API_KEY, ANTHROPIC_API_KEY, ...) unless LLM_API_KEY overrides it.
        llm_model=env.get("LLM_MODEL", "deepseek/deepseek-chat").strip(),
        llm_api_key=env.get("LLM_API_KEY", ""),
        llm_api_base=env.get("LLM_API_BASE", ""),
        # When set, model, key and endpoint come live from this Secrets Manager secret (llm_config.py) and the
        # LLM_* values above are only the fallback model; unset keeps the env-only setup (local, compose, evals).
        llm_secret_id=env.get("LLM_SECRET_ID", "").strip(),
        llm_secret_ttl_s=float(env.get("LLM_SECRET_TTL_S", "60")),
        scope_tag_key=env.get("DBOPS_SCOPE_TAG_KEY", "dbops:managed"),
        scope_tag_value=env.get("DBOPS_SCOPE_TAG_VALUE", "true"),
        aws_regions=_csv(env.get("DBOPS_AWS_REGIONS", "us-east-2")),
        aws_mcp_endpoint=env.get("AWS_MCP_ENDPOINT", "https://aws-mcp.us-east-1.api.aws/mcp"),
        aws_mcp_mode=env.get("AWS_MCP_MODE", "self-hosted").strip().lower(),
        mcp_tool_allowlist=_csv(env.get("MCP_TOOL_ALLOWLIST", DEFAULT_MCP_TOOL_ALLOWLIST)),
        health_url=env.get("HEALTH_URL", "http://health-analytics:8000"),
        users_file=Path(env.get("DBOPS_USERS_FILE", "/config/users.yaml")),
        service_token=env.get("DBOPS_SERVICE_TOKEN", ""),
        run_max_tool_calls=int(env.get("RUN_MAX_TOOL_CALLS", "15")),
        run_timeout_s=float(env.get("RUN_TIMEOUT_S", "300")),
        prices_file=Path(env.get("DBOPS_PRICES_FILE", "/config/prices.yaml")),
        auth=auth,
    )

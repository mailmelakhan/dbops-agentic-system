from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from dbops_core.auth import AuthConfig
from dbops_core.db import database_url_from_env


def _csv(value: str) -> tuple[str, ...]:
    return tuple(p.strip() for p in value.split(",") if p.strip())


@dataclass(frozen=True)
class ExecutorSettings:
    database_url: str
    users_file: Path
    service_token: str
    scope_tag_key: str
    scope_tag_value: str
    aws_regions: tuple[str, ...]
    workers: int
    restore_timeout_min: int
    snapshot_timeout_h: int
    modify_timeout_h: int
    auth: AuthConfig


def load_settings(env: Mapping[str, str]) -> ExecutorSettings:
    return ExecutorSettings(
        database_url=database_url_from_env(env, required=False),
        users_file=Path(env.get("DBOPS_USERS_FILE", "/config/users.yaml")),
        service_token=env.get("DBOPS_SERVICE_TOKEN", ""),
        scope_tag_key=env.get("DBOPS_SCOPE_TAG_KEY", "dbops:managed"),
        scope_tag_value=env.get("DBOPS_SCOPE_TAG_VALUE", "true"),
        aws_regions=_csv(env.get("DBOPS_AWS_REGIONS", "us-east-1")),
        workers=int(env.get("EXECUTOR_WORKERS", "4")),
        restore_timeout_min=int(env.get("RESTORE_TEST_TIMEOUT_MINUTES", "60")),
        snapshot_timeout_h=int(env.get("SNAPSHOT_TIMEOUT_HOURS", "12")),
        modify_timeout_h=int(env.get("MODIFY_TIMEOUT_HOURS", "3")),
        auth=AuthConfig.from_env(env),
    )


def check_profiles(env: Mapping[str, str]) -> None:
    """The executor holds the write credentials, so it must not share agent-api's AWS profile."""
    if env.get("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI") or env.get("AWS_WEB_IDENTITY_TOKEN_FILE"):
        return  # ECS or EKS: the task or pod role applies
    profile = env.get("EXECUTOR_AWS_PROFILE", "")
    if not profile or profile == env.get("AGENT_API_AWS_PROFILE"):
        raise RuntimeError("executor must use its own AWS profile")

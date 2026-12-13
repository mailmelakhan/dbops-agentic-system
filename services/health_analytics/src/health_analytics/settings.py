from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from dbops_core.auth import AuthConfig
from dbops_core.db import database_url_from_env


def _csv(value: str) -> tuple[str, ...]:
    return tuple(p.strip() for p in value.split(",") if p.strip())


def _queue_urls(value: str) -> dict[str, str]:
    urls: dict[str, str] = {}
    for pair in _csv(value):
        region, sep, url = (p.strip() for p in pair.partition("="))
        if not sep or not region or not url:
            raise ValueError(f"HEALTH_ALERTS_QUEUE_URLS: malformed pair {pair!r}, expected region=url")
        urls[region] = url
    return urls


@dataclass(frozen=True)
class HealthSettings:
    database_url: str
    users_file: Path
    service_token: str
    scope_tag_key: str
    scope_tag_value: str
    aws_regions: tuple[str, ...]
    env_tag_key: str
    poll_seconds: int
    queue_urls: dict[str, str]
    topic_arn: str
    config_path: Path
    auth: AuthConfig


def load_settings(env: Mapping[str, str]) -> HealthSettings:
    auth = AuthConfig.from_env(env)
    if auth.mode == "cognito" and not auth.internal_token:
        raise RuntimeError("AUTH_MODE=cognito requires DBOPS_INTERNAL_TOKEN")
    return HealthSettings(
        database_url=database_url_from_env(env, required=False),
        users_file=Path(env.get("DBOPS_USERS_FILE", "/config/users.yaml")),
        service_token=env.get("DBOPS_SERVICE_TOKEN", ""),
        scope_tag_key=env.get("DBOPS_SCOPE_TAG_KEY", "dbops:managed"),
        scope_tag_value=env.get("DBOPS_SCOPE_TAG_VALUE", "true"),
        aws_regions=_csv(env.get("DBOPS_AWS_REGIONS", "us-east-1")),
        env_tag_key=env.get("DBOPS_ENV_TAG_KEY", "env"),
        poll_seconds=int(env.get("HEALTH_POLL_SECONDS", "300")),
        queue_urls=_queue_urls(env.get("HEALTH_ALERTS_QUEUE_URLS", "")),
        topic_arn=env.get("HEALTH_ALERTS_TOPIC_ARN", ""),
        config_path=Path(env.get("DBOPS_HEALTH_CONFIG", "/config/health.yaml")),
        auth=auth,
    )


def check_settings(s: HealthSettings) -> None:
    """Startup checks, kept out of load_settings so tests can build partial settings."""
    problems = [f"no HEALTH_ALERTS_QUEUE_URLS entry for region {r}" for r in s.aws_regions if r not in s.queue_urls]
    if not s.topic_arn:
        problems.append("HEALTH_ALERTS_TOPIC_ARN is empty")
    if problems:
        raise RuntimeError("; ".join(problems))


def check_profiles(env: Mapping[str, str]) -> None:
    """health-analytics has its own AWS principal, so it must not share agent-api's or the executor's profile."""
    if env.get("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI") or env.get("AWS_WEB_IDENTITY_TOKEN_FILE"):
        return  # ECS or EKS: the task or pod role applies
    profile = env.get("HEALTH_AWS_PROFILE", "")
    if not profile or profile in (env.get("AGENT_API_AWS_PROFILE"), env.get("EXECUTOR_AWS_PROFILE")):
        raise RuntimeError("health-analytics must use its own AWS profile")

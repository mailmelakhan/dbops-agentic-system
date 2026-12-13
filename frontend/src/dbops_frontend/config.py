import os
from dataclasses import dataclass
from pathlib import Path

from dbops_core.auth import AuthConfig


@dataclass(frozen=True)
class Settings:
    agent_api_url: str
    executor_url: str
    health_url: str
    service_token: str
    users_file: Path
    auth: AuthConfig

    @property
    def auth_mode(self) -> str:
        return self.auth.mode


def load_settings() -> Settings:
    """Read settings from the environment on every call, so a changed env applies on the next rerun.

    In cognito mode the service token is never used, even if one is set: every call carries the user's bearer token.
    """
    auth = AuthConfig.from_env(os.environ)  # cognito mode without the COGNITO_* values fails here, naming the variable
    return Settings(
        agent_api_url=os.environ.get("AGENT_API_URL", "http://localhost:8000"),
        executor_url=os.environ.get("EXECUTOR_URL", "http://localhost:8000"),
        health_url=os.environ.get("HEALTH_URL", "http://localhost:8000"),
        service_token="" if auth.mode == "cognito" else os.environ.get("DBOPS_SERVICE_TOKEN", ""),
        users_file=Path(os.environ.get("DBOPS_USERS_FILE", "/config/users.yaml")),
        auth=auth,
    )

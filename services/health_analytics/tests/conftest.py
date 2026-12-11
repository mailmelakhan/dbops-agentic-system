from pathlib import Path

import bcrypt
import pytest
import yaml
from dbops_core.db import make_engine
from dbops_core.migrate import upgrade
from health_analytics.config import load_config
from health_analytics.settings import load_settings
from jsonschema import Draft202012Validator

TOKEN = "test-token"
REPO = Path(__file__).resolve().parents[3]
USERS = [("lakhan", "PRIVILEGED"), ("ankit", "PRIVILEGED"), ("geeta", "SAFE-WRITE"), ("amit", "READ")]


@pytest.fixture
def users_file(tmp_path):
    h = bcrypt.hashpw(b"pw", bcrypt.gensalt(4)).decode()
    users = [{"username": u, "display_name": u.title(), "role": r, "password_hash": h} for u, r in USERS]
    path = tmp_path / "users.yaml"
    path.write_text(yaml.safe_dump({"users": users}))
    return path


@pytest.fixture
def settings(users_file, tmp_path):
    return load_settings({"DBOPS_USERS_FILE": str(users_file), "DBOPS_SERVICE_TOKEN": TOKEN,
                          "DATABASE_URL": f"sqlite:///{tmp_path / 'health.db'}",
                          "DBOPS_HEALTH_CONFIG": str(REPO / "config" / "health.yaml")})


@pytest.fixture
def engine(settings):
    upgrade(settings.database_url)
    eng = make_engine(settings.database_url)
    yield eng
    eng.dispose()


@pytest.fixture
def cfg(settings):
    return load_config(settings.config_path)


class ContractChecker:
    """Validates a response body against contracts/health-analytics.yaml (like the executor's)."""

    def __init__(self):
        self.doc = yaml.safe_load((REPO / "contracts" / "health-analytics.yaml").read_text())

    def check(self, method: str, path: str, status: int, body) -> None:
        responses = self.doc["paths"][path][method]["responses"]
        response = responses[str(status)]
        if "$ref" in response:
            response = self.doc["components"]["responses"][response["$ref"].rsplit("/", 1)[-1]]
        schema = response["content"]["application/json"]["schema"]
        Draft202012Validator({**schema, "components": self.doc["components"]}).validate(body)


@pytest.fixture(scope="session")
def contract():
    return ContractChecker()

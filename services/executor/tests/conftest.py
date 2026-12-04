from datetime import UTC, datetime
from pathlib import Path

import bcrypt
import pytest
import yaml
from dbops_core.db import make_engine
from dbops_core.migrate import upgrade
from dbops_core.scope import ScopeResolver
from dbops_core_testing.fakes_rds import FakeRds
from executor.app import create_app
from executor.aws import RdsView
from executor.settings import load_settings
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

CONTRACTS = Path(__file__).resolve().parents[3] / "contracts"
TOKEN = "test-token"
KEY, VAL = "dbops:demo", "true"
APPROVE_NOW = datetime(2026, 11, 20, 10, 5, 30, tzinfo=UTC)  # a Friday, outside sun:03:00-sun:03:30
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
                          "DATABASE_URL": f"sqlite:///{tmp_path / 'exec.db'}"})


@pytest.fixture
def engine(settings):
    upgrade(settings.database_url)
    eng = make_engine(settings.database_url)
    yield eng
    eng.dispose()


@pytest.fixture
def app(settings, engine):
    return create_app(settings, engine, rds_view=None, scope=None, clock=None)


@pytest.fixture
def fake():
    return FakeRds()


@pytest.fixture
def aws_app(settings, engine, fake):
    """An app whose AWS reads go to FakeRds, with a live (uncached) scope and a fixed clock."""
    scope = ScopeResolver(lambda region: fake, settings.aws_regions, KEY, VAL, ttl_s=0)
    return create_app(settings, engine, rds_view=RdsView(lambda region: fake), scope=scope,
                      clock=lambda: APPROVE_NOW)


@pytest.fixture
def aws_client(aws_app):
    def make(username: str) -> TestClient:
        return TestClient(aws_app, headers={"X-DBOps-User": username, "X-DBOps-Service-Token": TOKEN})

    return make


@pytest.fixture
def client(app):
    def make(username: str) -> TestClient:
        return TestClient(app, headers={"X-DBOps-User": username, "X-DBOps-Service-Token": TOKEN})

    return make


class ContractChecker:
    def __init__(self):
        self.doc = yaml.safe_load((CONTRACTS / "executor.yaml").read_text())

    def check(self, method: str, path: str, status: int, body) -> None:
        schema = self.doc["paths"][path][method]["responses"][str(status)]["content"]["application/json"]["schema"]
        Draft202012Validator({**schema, "components": self.doc["components"]}).validate(body)


@pytest.fixture(scope="session")
def contract():
    return ContractChecker()

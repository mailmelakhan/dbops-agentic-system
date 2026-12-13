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
KEY, VAL = "dbops:managed", "true"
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
                          "DATABASE_URL": f"sqlite:///{tmp_path / 'exec.db'}",
                          "DBOPS_AWS_REGIONS": "us-east-1"})  # the fakes' region, not the default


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
        response = self.doc["paths"][path][method]["responses"][str(status)]
        if "$ref" in response:  # a shared response under components/responses
            response = self.doc["components"]["responses"][response["$ref"].rsplit("/", 1)[-1]]
        schema = response["content"]["application/json"]["schema"]
        Draft202012Validator({**schema, "components": self.doc["components"]}).validate(body)


@pytest.fixture(scope="session")
def contract():
    return ContractChecker()


END_STATES = ("succeeded", "failed", "cancelled", "failed_cleanup_pending")


@pytest.fixture
def served_cr(settings, engine, users_file):
    """GET /change-requests/{id} from agent-api over the executor's database, checked against agent-api.yaml's
    ChangeRequest: what the executor writes is what agent-api serves (final review F-4)."""
    from agent_api.app import create_app as agent_app
    from agent_api.settings import load_settings as agent_settings
    from agent_api.store import Store

    class NoRunner:
        def start(self, *a):
            raise AssertionError("no runs here")

    cfg = agent_settings({"DBOPS_USERS_FILE": str(users_file), "DBOPS_SERVICE_TOKEN": TOKEN,
                          "DATABASE_URL": settings.database_url})
    client = TestClient(agent_app(cfg, Store(settings.database_url), NoRunner()),
                        headers={"X-DBOps-User": "amit", "X-DBOps-Service-Token": TOKEN})
    doc = yaml.safe_load((CONTRACTS / "agent-api.yaml").read_text())
    schema = doc["paths"]["/change-requests/{id}"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    validator = Draft202012Validator({**schema, "components": doc["components"]})

    def get(cr_id: str) -> dict:
        r = client.get(f"/change-requests/{cr_id}")
        assert r.status_code == 200, r.text
        validator.validate(r.json())
        return r.json()

    return get


@pytest.fixture(autouse=True)
def _end_states_served_per_contract(request):
    """Every CR a test leaves in an end state (succeeded, failed, cancelled, failed_cleanup_pending) must be served
    by agent-api as a valid ChangeRequest. The step tests drive each change type down each path: tags, snapshot and
    delete-snapshot succeed and fail (test_steps_basic); restore tests succeed, fail and end failed_cleanup_pending
    (test_restore); resizes succeed, fail, are cancelled and are applied before the cancel (test_resize). Other
    modules tamper with rows on purpose, so the check is limited to these three."""
    module = request.module.__name__.rpartition(".")[2]
    if "engine" not in request.fixturenames or module not in ("test_steps_basic", "test_restore", "test_resize"):
        yield
        return
    engine, get = request.getfixturevalue("engine"), request.getfixturevalue("served_cr")
    yield
    from dbops_core import crs
    with engine.connect() as conn:
        ended = [c for c in crs.list_crs(conn) if c["status"] in END_STATES]
    for cr in ended:
        get(cr["id"])

from collections.abc import Callable
from typing import Any, Protocol

import boto3
import httpx
from dbops_core import reports
from dbops_core.errors import install_error_handlers
from dbops_core.identity import Caller, load_roles
from fastapi import FastAPI

from agent_api import fleet_bridge, routes_changes, routes_conversations
from agent_api.settings import Settings
from agent_api.store import Store


class RunnerProtocol(Protocol):
    def start(self, run_id: str, caller: Caller, conversation_id: str, message: str) -> None: ...


def _default_rds(region: str):
    return boto3.client("rds", region_name=region)


def create_app(settings: Settings, store: Store, runner: RunnerProtocol, *,
               rds_client_factory: Callable[[str], Any] = _default_rds,
               mock_transport: httpx.BaseTransport | None = None) -> FastAPI:
    app = FastAPI(title="DB Ops agent-api")
    app.state.settings = settings
    app.state.service_token = settings.service_token
    app.state.roles = load_roles(settings.users_file)
    app.state.store = store
    app.state.runner = runner
    app.state.rds_client_factory = rds_client_factory
    install_error_handlers(app)
    store.fail_running_runs("agent-api restarted")
    with store.engine.begin() as conn:  # their builder threads died with the old process
        reports.fail_generating(conn, "change_history", "agent-api restarted")

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    app.include_router(routes_conversations.router)
    app.include_router(routes_changes.router)
    app.include_router(fleet_bridge.router(settings.mock_backend_url, mock_transport))
    return app

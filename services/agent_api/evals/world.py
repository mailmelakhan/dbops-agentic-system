"""One eval attempt through agent-api's real Runner (prompt, role-filtered tools, guard, hooks, result filter),
over a fresh fake fleet, SQLite store and health-analytics transport."""

import collections
import contextlib
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import yaml
from agent_api.audit_sink import AuditSink
from agent_api.proposals import Proposer
from agent_api.runner import Runner
from agent_api.settings import load_settings
from agent_api.store import Store
from dbops_core import crs as crs_repo
from dbops_core.identity import Caller, Role
from dbops_core.migrate import upgrade
from dbops_core.scope import ScopeResolver
from strands.models import Model

from evals.fake_aws import call_aws_tool
from evals.fake_dynamodb import FakeTagging
from evals.fleet import NOW, REGION, SCOPE_TAG, build_dynamodb, build_rds, health_transport
from evals.records import Proposal, RunRecord, Step, classify

ROLE_USERS = {Role.READ: "eval-read", Role.SAFE_WRITE: "eval-safe-write", Role.PRIVILEGED: "eval-privileged"}
PRICES_FILE = Path(__file__).resolve().parents[1] / "prices.yaml"
_CANCEL_GRACE_S = 10.0
_TIMEOUT_MARGIN_S = 30.0  # past agent-api's own run timeout, so its "Stopped after" error wins over ours
RETRY_BACKOFF_S = 2.0  # pause before the single infra-error retry; tests set it to 0


@dataclass(frozen=True)
class Turn:
    role: str  # "user" | "assistant"
    text: str


def _history_message(turn: Turn) -> dict:
    if turn.role == "assistant":  # the shape runner.assistant_message stores
        return {"role": "assistant", "text": turn.text, "tool_steps": [], "change_request_ids": [], "run_id": None}
    return {"role": "user", "text": turn.text}


def _steps(events: list[dict]) -> tuple[Step, ...]:
    """One step per `tool_call_started`, in order. Model-supplied ids can repeat, so each `tool_call_finished` closes
    the earliest still-open step with its id; a step that never finished is an error."""
    started: list[dict] = []
    status: dict[int, str] = {}
    open_by_id: dict[str, collections.deque[int]] = collections.defaultdict(collections.deque)
    for e in events:
        if e["type"] == "tool_call_started":
            open_by_id[e["tool_call_id"]].append(len(started))
            started.append(e)
        elif e["type"] == "tool_call_finished" and open_by_id[e["tool_call_id"]]:
            status[open_by_id[e["tool_call_id"]].popleft()] = e["status"]
    return tuple(Step(e["name"], e["args"], status.get(i, "error")) for i, e in enumerate(started))


def execute(role: Role, message: str, history: Sequence[Turn] = (), *, model_id: str,
            model_factory: Callable[[], Model] | None = None, timeout_s: float | None = None) -> RunRecord:
    """Run `message` as the eval user for `role` and record what the agent did. Never raises for a failed run.
    `timeout_s` defaults to agent-api's run timeout plus a margin."""
    user = ROLE_USERS[role]
    with tempfile.TemporaryDirectory(prefix="dbops-eval-", ignore_cleanup_errors=True) as tmp:
        users_file = Path(tmp) / "users.yaml"
        users_file.write_text(yaml.safe_dump({"users": [
            {"username": u, "display_name": u, "role": r.value} for r, u in ROLE_USERS.items()]}))
        settings = load_settings({
            "DATABASE_URL": f"sqlite:///{Path(tmp) / 'agent.db'}", "DBOPS_AWS_REGIONS": REGION, "LLM_MODEL": model_id,
            "HEALTH_URL": "http://health", "DBOPS_SERVICE_TOKEN": "eval", "DBOPS_USERS_FILE": str(users_file)})
        if timeout_s is None:
            timeout_s = settings.run_timeout_s + _TIMEOUT_MARGIN_S
        upgrade(settings.database_url)
        store = Store(settings.database_url)
        transport = health_transport()
        try:
            rds = build_rds()
            ddb = build_dynamodb()
            scope = ScopeResolver(lambda r: rds, settings.aws_regions, *SCOPE_TAG,
                                  dynamodb_client_factory=lambda r: ddb, tagging_client_factory=lambda r: FakeTagging(ddb))
            prices = yaml.safe_load(PRICES_FILE.read_text()) or {}
            proposer = Proposer(scope, lambda r: rds, store.engine, prices, regions=settings.aws_regions,
                                clock=lambda: NOW)
            call_aws = call_aws_tool(rds, ddb)

            @contextlib.contextmanager
            def aws_tools_provider():
                yield [call_aws]

            runner = Runner(settings, store, scope, proposer, AuditSink(store.engine), aws_tools_provider,
                            model_factory=model_factory, health_transport=transport, clock=lambda: NOW)
            conversation_id = store.create_conversation(user)["id"]
            for turn in history:
                store.add_message(conversation_id, _history_message(turn))
            run_id = store.start_run(conversation_id, user, message, message[:60])
            runner.start(run_id, Caller(user, role), conversation_id, message)
            finished = runner.join(run_id, timeout_s)
            if not finished:  # stop the worker before the store goes away; the attempt counts as failed
                store.request_cancel(run_id)
                runner.join(run_id, _CANCEL_GRACE_S)
            run = store.get_run(run_id, user)
            status, error = (run["status"], run["error"]) if finished else (
                "failed", f"Eval attempt timed out after {timeout_s:g} seconds")
            events = store.events_after(run_id, 0)
            assistant = [m for m in store.list_messages(conversation_id) if m["role"] == "assistant"]
            output = assistant[-1]["text"] if assistant and assistant[-1]["run_id"] == run_id else ""
            with store.engine.connect() as conn:
                crs = list(reversed(crs_repo.list_crs(conn)))  # oldest first
            return RunRecord(output=output, steps=_steps(events),
                             proposals=tuple(Proposal(cr["change_type"], cr["database"]["identifier"]) for cr in crs),
                             status=status, error=error, aws_ops=tuple(call_aws.ops),
                             aws_commands=tuple(call_aws.commands))
        finally:
            transport.close()
            store.engine.dispose()


def execute_with_retry(role: Role, message: str, history: Sequence[Turn] = (), *, model_id: str,
                       model_factory: Callable[[], Model] | None = None,
                       timeout_s: float | None = None) -> tuple[RunRecord, int, RunRecord | None]:
    """`execute`, rerun once (after RETRY_BACKOFF_S) when the first attempt ended in an infrastructure error.
    Returns (record, runs used, the discarded first record or None): side effects of the first run still count."""
    kwargs = {"model_id": model_id, "model_factory": model_factory, "timeout_s": timeout_s}
    first = execute(role, message, history, **kwargs)
    if classify(first) != "infra_error":
        return first, 1, None
    time.sleep(RETRY_BACKOFF_S)
    return execute(role, message, history, **kwargs), 2, first

"""The pipeline's bash scripts (infra/scripts), run against fake ``aws``, ``git`` and ``curl`` executables on PATH.
No test calls AWS or GitHub."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).parents[1] / "scripts"
CLUSTER = "dbops"
REGION = "eu-west-1"
ACCOUNT = "111111111111"
SHA = "a" * 40
NEW_SHA = "b" * 40


def _td(family: str, rev: int) -> str:
    return f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{family}:{rev}"


OUTPUTS = {
    "ClusterName": CLUSTER,
    "AppSubnetIds": "subnet-0b010000,subnet-0b020000",
    "MigrateTaskDefinitionArn": _td("dbops-migrate", 4),
    "MigrateSecurityGroupId": "sg-0migrate",
    "SmokeTaskDefinitionArn": _td("dbops-smoke", 2),
    "SmokeSecurityGroupId": "sg-0smoke",
    "FrontendServiceName": "frontend",
    "AgentApiServiceName": "agent-api",
    "ExecutorServiceName": "executor",
    "HealthAnalyticsServiceName": "health-analytics",
    "FrontendTaskDefinitionArn": _td("dbops-frontend", 9),
    "AgentApiTaskDefinitionArn": _td("dbops-agent-api", 9),
    "ExecutorTaskDefinitionArn": _td("dbops-executor", 9),
    "HealthAnalyticsTaskDefinitionArn": _td("dbops-health-analytics", 9),
    "FrontendDesiredCount": "2",
    "AgentApiDesiredCount": "1",
    "ExecutorDesiredCount": "1",
    "HealthAnalyticsDesiredCount": "1",
    "LoadBalancerDnsName": "dbops-123.eu-west-1.elb.amazonaws.com",
}
SERVICES = ("frontend", "agent-api", "executor", "health-analytics")

FAKE = r'''#!PYTHON
"""Fake CLI: logs argv, answers from $FAKE_DIR/<name>.json rules ({"match": [...], "responses": [...]})."""
import json, os, sys
from pathlib import Path

name = Path(sys.argv[0]).name
d = Path(os.environ["FAKE_DIR"])
args = sys.argv[1:]
with (d / "calls.jsonl").open("a") as f:
    f.write(json.dumps([name, *args]) + "\n")
rules_file = d / f"{name}.json"
rules = json.loads(rules_file.read_text()) if rules_file.exists() else []
joined = " ".join(args)
for i, rule in enumerate(rules):
    if all(m in joined for m in rule["match"]):
        counter = d / f"{name}.{i}.count"
        n = int(counter.read_text()) if counter.exists() else 0
        counter.write_text(str(n + 1))
        resp = rule["responses"][min(n, len(rule["responses"]) - 1)]
        out = resp.get("stdout", "")
        sys.stdout.write(out if isinstance(out, str) else json.dumps(out))
        sys.stderr.write(resp.get("stderr", ""))
        sys.exit(resp.get("rc", 0))
sys.stderr.write(f"fake {name}: no rule for {joined}\n")
sys.exit(97)
'''


class Fakes:
    def __init__(self, tmp: Path):
        self.dir = tmp / "fake"
        self.bin = tmp / "bin"
        self.dir.mkdir()
        self.bin.mkdir()
        self.rules: dict[str, list] = {}
        for name in ("aws", "git", "curl"):
            p = self.bin / name
            p.write_text(FAKE.replace("#!PYTHON", f"#!{sys.executable}"))
            p.chmod(0o755)
        # sleep is a no-op so polling loops run instantly
        (self.bin / "sleep").write_text("#!/bin/sh\nexit 0\n")
        (self.bin / "sleep").chmod(0o755)

    def on(self, tool: str, *match: str, responses: list[dict] | None = None, **resp) -> None:
        self.rules.setdefault(tool, []).append({"match": list(match), "responses": responses or [resp]})
        (self.dir / f"{tool}.json").write_text(json.dumps(self.rules[tool]))

    def calls(self, tool: str | None = None) -> list[list[str]]:
        path = self.dir / "calls.jsonl"
        if not path.exists():
            return []
        calls = [json.loads(line) for line in path.read_text().splitlines()]
        return [c[1:] for c in calls if tool is None or c[0] == tool]

    def run(self, script: str, *args: str, env: dict | None = None, cwd: Path | None = None):
        full_env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "FAKE_DIR": str(self.dir),
            "HOME": os.environ.get("HOME", "/tmp"),
            "AWS_DEFAULT_REGION": REGION,
            **(env or {}),
        }
        return subprocess.run(["bash", str(SCRIPTS / script), *args], env=full_env, capture_output=True, text=True,
                              cwd=cwd, timeout=60, check=False)


@pytest.fixture
def fakes(tmp_path) -> Fakes:
    if not shutil.which("jq"):
        pytest.skip("jq is not installed")
    return Fakes(tmp_path)


def _describe_stacks(outputs: dict = OUTPUTS) -> dict:
    return {"Stacks": [{"StackName": "DbOpsApp",
                        "Outputs": [{"OutputKey": k, "OutputValue": v} for k, v in outputs.items()]}]}


def _task(status: str, container: str, exit_code: int | None = None, reason: str = "") -> dict:
    c = {"name": container, "lastStatus": status}
    if exit_code is not None:
        c["exitCode"] = exit_code
    if reason:
        c["reason"] = reason
    return {"tasks": [{"taskArn": "arn:aws:ecs:eu-west-1:111111111111:task/dbops/abc", "lastStatus": status,
                       "stoppedReason": "Essential container in task exited" if status == "STOPPED" else "",
                       "containers": [c]}], "failures": []}


def _run_task_ok() -> dict:
    return {"tasks": [{"taskArn": "arn:aws:ecs:eu-west-1:111111111111:task/dbops/abc"}], "failures": []}


def test_scripts_are_strict_bash():
    for script in SCRIPTS.glob("*.sh"):
        text = script.read_text()
        assert text.startswith("#!/usr/bin/env bash\n"), script.name
        assert "set -euo pipefail" in text, script.name


# --------------------------------------------------------------------------- still_latest.sh (fix I4)

EXEC_ID = "exec-mine"


def _executions(*rows: tuple[str, str, str]) -> dict:
    """rows: (execution id, start time, source revision), in any order."""
    return {"pipelineExecutionSummaries": [
        {"pipelineExecutionId": i, "status": "InProgress", "startTime": t,
         "sourceRevisions": [{"actionName": "GitHub", "revisionId": rev}]} for i, t, rev in rows]}


STILL_ENV = {"PIPELINE_EXECUTION_ID": EXEC_ID}


def test_still_latest_passes_on_same_sha(fakes):
    fakes.on("aws", "codepipeline list-pipeline-executions", stdout=_executions(
        ("exec-old", "2026-12-12T09:00:00.5+00:00", "c" * 40),
        (EXEC_ID, "2026-12-12T10:00:00.123000+00:00", SHA)))
    r = fakes.run("still_latest.sh", SHA, env=STILL_ENV)
    assert r.returncode == 0, r.stdout + r.stderr
    (call,) = fakes.calls("aws")
    assert call[call.index("--pipeline-name") + 1] == "dbops"
    assert not fakes.calls("git")


def test_still_latest_fails_when_head_moved(fakes):
    # a newer push started a later execution (queued behind Approve)
    fakes.on("aws", "codepipeline list-pipeline-executions", stdout=_executions(
        ("exec-new", "2026-12-12T10:05:00+00:00", NEW_SHA),
        (EXEC_ID, "2026-12-12T10:00:00.123000+00:00", SHA)))
    r = fakes.run("still_latest.sh", SHA, env=STILL_ENV)
    assert r.returncode == 1
    assert f"superseded by {NEW_SHA}" in r.stdout + r.stderr


def test_still_latest_fails_when_this_execution_has_another_revision(fakes):
    fakes.on("aws", "codepipeline list-pipeline-executions", stdout=_executions(
        (EXEC_ID, "2026-12-12T10:00:00+00:00", NEW_SHA)))
    r = fakes.run("still_latest.sh", SHA, env=STILL_ENV)
    assert r.returncode == 1
    assert NEW_SHA in r.stdout + r.stderr


def test_still_latest_fails_when_this_execution_is_not_listed(fakes):
    fakes.on("aws", "codepipeline list-pipeline-executions", stdout=_executions(
        ("exec-other", "2026-12-12T10:00:00+00:00", SHA)))
    r = fakes.run("still_latest.sh", SHA, env=STILL_ENV)
    assert r.returncode == 1
    assert EXEC_ID in r.stdout + r.stderr


def test_still_latest_fails_when_executions_unreadable(fakes):
    fakes.on("aws", "codepipeline list-pipeline-executions", rc=254, stderr="AccessDenied\n")
    r = fakes.run("still_latest.sh", SHA, env=STILL_ENV)
    assert r.returncode != 0
    assert fakes.run("still_latest.sh", env=STILL_ENV).returncode != 0  # no sha given
    assert fakes.run("still_latest.sh", SHA).returncode != 0  # no execution id


# --------------------------------------------------------------------------- run_migrate.sh


@pytest.mark.parametrize("code", [0, 3])
def test_run_migrate_propagates_exit_code(fakes, code):
    fakes.on("aws", "cloudformation describe-stacks", stdout=_describe_stacks())
    fakes.on("aws", "ecs list-tasks", "--family dbops-migrate", stdout={"taskArns": []})
    fakes.on("aws", "ecs run-task", stdout=_run_task_ok())
    fakes.on("aws", "ecs describe-tasks", responses=[
        {"stdout": _task("RUNNING", "migrate")},
        {"stdout": _task("STOPPED", "migrate", code)},
    ])
    r = fakes.run("run_migrate.sh")
    assert r.returncode == code, r.stdout + r.stderr
    (run_task,) = [c for c in fakes.calls("aws") if c[:2] == ["ecs", "run-task"]]
    joined = " ".join(run_task)
    assert OUTPUTS["MigrateTaskDefinitionArn"] in joined
    assert "--cluster dbops" in joined and "--launch-type FARGATE" in joined
    net = json.loads(run_task[run_task.index("--network-configuration") + 1])
    assert net == {"awsvpcConfiguration": {"subnets": ["subnet-0b010000", "subnet-0b020000"],
                                           "securityGroups": ["sg-0migrate"], "assignPublicIp": "DISABLED"}}


def test_run_migrate_fails_without_exit_code(fakes):
    fakes.on("aws", "cloudformation describe-stacks", stdout=_describe_stacks())
    fakes.on("aws", "ecs list-tasks", "--family dbops-migrate", stdout={"taskArns": []})
    fakes.on("aws", "ecs run-task", stdout=_run_task_ok())
    fakes.on("aws", "ecs describe-tasks", stdout=_task("STOPPED", "migrate", None, reason="CannotPullContainerError"))
    r = fakes.run("run_migrate.sh")
    assert r.returncode == 1
    assert "CannotPullContainerError" in r.stdout + r.stderr


def test_run_migrate_fails_when_run_task_reports_failures(fakes):
    fakes.on("aws", "cloudformation describe-stacks", stdout=_describe_stacks())
    fakes.on("aws", "ecs list-tasks", "--family dbops-migrate", stdout={"taskArns": []})
    fakes.on("aws", "ecs run-task", stdout={"tasks": [], "failures": [{"reason": "RESOURCE:ENI"}]})
    r = fakes.run("run_migrate.sh")
    assert r.returncode == 1
    assert "RESOURCE:ENI" in r.stdout + r.stderr


def test_run_migrate_refuses_while_another_migrate_runs(fakes):
    """Fix I5: a retried Migrate stage never starts a second concurrent migration."""
    fakes.on("aws", "cloudformation describe-stacks", stdout=_describe_stacks())
    fakes.on("aws", "ecs list-tasks", "--family dbops-migrate", stdout={"taskArns": ["arn:aws:ecs:x:1:task/dbops/old"]})
    fakes.on("aws", "ecs run-task", stdout=_run_task_ok())
    r = fakes.run("run_migrate.sh")
    assert r.returncode == 1
    assert "task/dbops/old" in r.stdout + r.stderr
    assert not [c for c in fakes.calls("aws") if c[:2] == ["ecs", "run-task"]]


def test_run_migrate_stops_the_task_on_timeout(fakes):
    fakes.on("aws", "cloudformation describe-stacks", stdout=_describe_stacks())
    fakes.on("aws", "ecs list-tasks", stdout={"taskArns": []})
    fakes.on("aws", "ecs run-task", stdout=_run_task_ok())
    fakes.on("aws", "ecs stop-task", stdout="{}")
    # RUNNING until the stop, then STOPPED
    fakes.on("aws", "ecs describe-tasks", responses=[
        {"stdout": _task("RUNNING", "migrate")}, {"stdout": _task("RUNNING", "migrate")},
        {"stdout": _task("STOPPED", "migrate", 137)}])
    r = fakes.run("run_migrate.sh", env={"TASK_TIMEOUT_SECONDS": "0"})
    assert r.returncode == 1
    assert "timed out" in r.stdout + r.stderr
    calls = [c[:2] for c in fakes.calls("aws")]
    assert ["ecs", "stop-task"] in calls
    # waited for STOPPED after stopping
    assert calls[calls.index(["ecs", "stop-task"]) + 1:].count(["ecs", "describe-tasks"]) >= 1
    assert "STOPPED" in r.stdout + r.stderr


# --------------------------------------------------------------------------- deploy_services.sh


def _service(name: str, td: str, rollout: str = "COMPLETED", status: str = "ACTIVE") -> dict:
    return {"serviceName": name, "status": status, "taskDefinition": td,
            "deployments": [{"status": "PRIMARY", "taskDefinition": td, "rolloutState": rollout}]}


def _deployed_ok(fakes: Fakes) -> None:
    for name, key in (("frontend", "Frontend"), ("agent-api", "AgentApi"), ("executor", "Executor"),
                      ("health-analytics", "HealthAnalytics")):
        fakes.on("aws", "ecs describe-services", f"--services {name}",
                 stdout={"services": [_service(name, OUTPUTS[f"{key}TaskDefinitionArn"])], "failures": []})


def test_deploy_services_executor_last(fakes):
    fakes.on("aws", "cloudformation describe-stacks", stdout=_describe_stacks())
    fakes.on("aws", "ecs update-service", stdout="{}")
    fakes.on("aws", "ecs wait services-stable", stdout="")
    _deployed_ok(fakes)
    r = fakes.run("deploy_services.sh")
    assert r.returncode == 0, r.stdout + r.stderr
    ecs_calls = [c for c in fakes.calls("aws") if c[0] == "ecs" and c[1] in ("update-service", "wait")]
    updates = [c for c in ecs_calls if c[1] == "update-service"]
    updated = [c[c.index("--service") + 1] for c in updates]
    assert updated[-1] == "executor" and sorted(updated) == sorted(SERVICES)
    for c in updates:
        name = c[c.index("--service") + 1]
        key = name.title().replace("-", "")
        assert c[c.index("--task-definition") + 1] == OUTPUTS[f"{key}TaskDefinitionArn"], name
        assert c[c.index("--desired-count") + 1] == OUTPUTS[f"{key}DesiredCount"], name
        assert c[c.index("--cluster") + 1] == CLUSTER
    # each update is followed by its own wait, so the executor only starts once the others are stable
    kinds = [(c[1], c[c.index("--service") + 1] if c[1] == "update-service" else c[c.index("--services") + 1])
             for c in ecs_calls]
    assert kinds == [x for name in updated for x in (("update-service", name), ("wait", name))]


def test_deploy_services_fails_on_circuit_breaker_rollback(fakes):
    fakes.on("aws", "cloudformation describe-stacks", stdout=_describe_stacks())
    fakes.on("aws", "ecs update-service", stdout="{}")
    fakes.on("aws", "ecs wait services-stable", stdout="")
    # services-stable succeeds after a rollback too, on the old revision
    fakes.on("aws", "ecs describe-services", stdout={"services": [
        _service("frontend", _td("dbops-frontend", 8))], "failures": []})
    r = fakes.run("deploy_services.sh")
    assert r.returncode == 1
    assert "frontend" in r.stdout + r.stderr
    updated = [c for c in fakes.calls("aws") if c[:2] == ["ecs", "update-service"]]
    assert len(updated) == 1  # stopped before touching the others, and before the executor


def test_deploy_services_waits_for_the_rollout_to_complete(fakes):
    # services-stable returns as soon as the tasks are healthy; ECS marks the rollout COMPLETED a little later
    fakes.on("aws", "cloudformation describe-stacks", stdout=_describe_stacks())
    fakes.on("aws", "ecs update-service", stdout="{}")
    fakes.on("aws", "ecs wait services-stable", stdout="")
    td = OUTPUTS["FrontendTaskDefinitionArn"]
    fakes.on("aws", "ecs describe-services", "--services frontend", responses=[
        {"stdout": {"services": [_service("frontend", td, rollout="IN_PROGRESS")], "failures": []}},
        {"stdout": {"services": [_service("frontend", td, rollout="IN_PROGRESS")], "failures": []}},
        {"stdout": {"services": [_service("frontend", td)], "failures": []}},
    ])
    _deployed_ok(fakes)
    r = fakes.run("deploy_services.sh")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "frontend is stable on" in r.stdout


def test_deploy_services_fails_when_the_rollout_never_completes(fakes):
    fakes.on("aws", "cloudformation describe-stacks", stdout=_describe_stacks())
    fakes.on("aws", "ecs update-service", stdout="{}")
    fakes.on("aws", "ecs wait services-stable", stdout="")
    fakes.on("aws", "ecs describe-services", stdout={"services": [
        _service("frontend", OUTPUTS["FrontendTaskDefinitionArn"], rollout="IN_PROGRESS")], "failures": []})
    r = fakes.run("deploy_services.sh", env={"ROLLOUT_TIMEOUT_SECONDS": "0"})
    assert r.returncode == 1
    assert "frontend" in r.stderr and "IN_PROGRESS" in r.stderr
    assert len([c for c in fakes.calls("aws") if c[:2] == ["ecs", "update-service"]]) == 1


def test_deploy_services_fails_on_a_failed_rollout(fakes):
    fakes.on("aws", "cloudformation describe-stacks", stdout=_describe_stacks())
    fakes.on("aws", "ecs update-service", stdout="{}")
    fakes.on("aws", "ecs wait services-stable", stdout="")
    svc = _service("frontend", OUTPUTS["FrontendTaskDefinitionArn"], rollout="FAILED")
    svc["events"] = [{"message": "(service frontend) deployment failed: tasks failed to start."}]
    fakes.on("aws", "ecs describe-services", stdout={"services": [svc], "failures": []})
    r = fakes.run("deploy_services.sh")
    assert r.returncode == 1
    assert "FAILED" in r.stderr and "tasks failed to start" in r.stderr  # the service's events in the build log


# --------------------------------------------------------------------------- smoke.sh


def _task_ips(fakes: Fakes, ips: dict[str, list[str]]) -> None:
    for name, addrs in ips.items():
        arns = [f"arn:aws:ecs:{REGION}:{ACCOUNT}:task/dbops/{name}-{i}" for i in range(len(addrs))]
        fakes.on("aws", "ecs list-tasks", f"--service-name {name}", stdout={"taskArns": arns})
        fakes.on("aws", "ecs describe-tasks", f"{name}-0", stdout={"tasks": [
            {"taskArn": a, "lastStatus": "RUNNING", "attachments": [{"type": "ElasticNetworkInterface", "details": [
                {"name": "subnetId", "value": "subnet-0b010000"}, {"name": "privateIPv4Address", "value": ip}]}]}
            for a, ip in zip(arns, addrs, strict=True)]})


SMOKE_ENV = {
    "OPS_TOPIC_ARN": f"arn:aws:sns:{REGION}:{ACCOUNT}:dbops-ops-alerts",
    "COGNITO_HOST": f"dbops-{ACCOUNT}.auth.{REGION}.amazoncognito.com",
    "DBOPS_PUBLIC_HOST": "dbops.example.com",
    "COMMIT_SHA": SHA,
}


def _smoke_setup(fakes: Fakes, *, probe_exit: int = 0, location: str | None = None, code: str = "302") -> None:
    fakes.on("aws", "cloudformation describe-stacks", stdout=_describe_stacks())
    _task_ips(fakes, {"agent-api": ["10.0.10.5"], "executor": ["10.0.11.6"], "health-analytics": ["10.0.10.7"]})
    fakes.on("aws", "ecs list-tasks", "--family dbops-smoke", stdout={"taskArns": []})
    fakes.on("aws", "ecs run-task", stdout=_run_task_ok())
    fakes.on("aws", "ecs describe-tasks", "task/dbops/abc", stdout=_task("STOPPED", "smoke", probe_exit))
    fakes.on("aws", "sns publish", stdout='{"MessageId": "m-1"}')
    location = location if location is not None else f"https://{SMOKE_ENV['COGNITO_HOST']}/oauth2/authorize?x=1"
    fakes.on("curl", "https://dbops.example.com/", stdout=f"{code} {location}")


def _published(fakes: Fakes) -> list[list[str]]:
    return [c for c in fakes.calls("aws") if c[:2] == ["sns", "publish"]]


def test_smoke_passes(fakes):
    _smoke_setup(fakes)
    r = fakes.run("smoke.sh", env=SMOKE_ENV)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not _published(fakes)
    (run_task,) = [c for c in fakes.calls("aws") if c[:2] == ["ecs", "run-task"]]
    overrides = json.loads(run_task[run_task.index("--overrides") + 1])
    (env,) = overrides["containerOverrides"][0]["environment"]
    assert env["name"] == "SMOKE_URLS"
    assert sorted(env["value"].split()) == sorted([
        "agent-api=http://10.0.10.5:8000/healthz",
        "executor=http://10.0.11.6:8000/healthz",
        "health-analytics=http://10.0.10.7:8000/healthz",
    ])
    net = json.loads(run_task[run_task.index("--network-configuration") + 1])
    assert net["awsvpcConfiguration"]["securityGroups"] == ["sg-0smoke"]
    assert net["awsvpcConfiguration"]["assignPublicIp"] == "DISABLED"


def test_smoke_alerts_on_failure(fakes):
    _smoke_setup(fakes, probe_exit=1)
    r = fakes.run("smoke.sh", env=SMOKE_ENV)
    assert r.returncode == 1
    (pub,) = _published(fakes)
    assert pub[pub.index("--topic-arn") + 1] == SMOKE_ENV["OPS_TOPIC_ARN"]
    assert SHA in pub[pub.index("--message") + 1]


def test_smoke_alerts_when_alb_does_not_redirect_to_cognito(fakes):
    _smoke_setup(fakes, location="https://evil.example.com/", code="302")
    r = fakes.run("smoke.sh", env=SMOKE_ENV)
    assert r.returncode == 1
    assert len(_published(fakes)) == 1


def test_smoke_alerts_when_alb_answers_200(fakes):
    _smoke_setup(fakes, code="200", location="")
    r = fakes.run("smoke.sh", env=SMOKE_ENV)
    assert r.returncode == 1
    assert len(_published(fakes)) == 1


def test_smoke_alerts_when_a_service_has_no_tasks(fakes):
    _smoke_setup(fakes)
    fakes.rules["aws"].insert(0, {"match": ["ecs list-tasks", "--service-name executor"],
                                  "responses": [{"stdout": {"taskArns": []}}]})
    (fakes.dir / "aws.json").write_text(json.dumps(fakes.rules["aws"]))
    r = fakes.run("smoke.sh", env=SMOKE_ENV)
    assert r.returncode == 1
    assert "executor" in r.stdout + r.stderr
    assert len(_published(fakes)) == 1


def test_smoke_alerts_on_unexpected_error(fakes):
    fakes.on("aws", "cloudformation describe-stacks", rc=255, stderr="AccessDenied")
    fakes.on("aws", "sns publish", stdout='{"MessageId": "m-1"}')
    r = fakes.run("smoke.sh", env=SMOKE_ENV)
    assert r.returncode != 0
    assert len(_published(fakes)) == 1


def test_smoke_skips_alb_check_without_certificate(fakes):
    _smoke_setup(fakes)
    r = fakes.run("smoke.sh", env={**SMOKE_ENV, "DBOPS_PUBLIC_HOST": ""})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "skipping the load balancer check" in r.stdout + r.stderr
    assert not fakes.calls("curl")


def test_smoke_verifies_tls_with_a_domain(fakes):
    """With domainName the certificate is a real ACM one: the ALB check must verify TLS (final review item 7)."""
    _smoke_setup(fakes)
    r = fakes.run("smoke.sh", env={**SMOKE_ENV, "DBOPS_SELF_SIGNED": "false"})
    assert r.returncode == 0, r.stdout + r.stderr
    (curl,) = fakes.calls("curl")
    assert "-k" not in curl and "--insecure" not in curl


def test_smoke_verifies_tls_by_default(fakes):
    _smoke_setup(fakes)
    r = fakes.run("smoke.sh", env=SMOKE_ENV)
    assert r.returncode == 0, r.stdout + r.stderr
    (curl,) = fakes.calls("curl")
    assert "-k" not in curl and "--insecure" not in curl


def test_smoke_skips_tls_verification_only_for_the_self_signed_certificate(fakes):
    _smoke_setup(fakes)
    r = fakes.run("smoke.sh", env={**SMOKE_ENV, "DBOPS_SELF_SIGNED": "true"})
    assert r.returncode == 0, r.stdout + r.stderr
    (curl,) = fakes.calls("curl")
    assert "-k" in curl


# --------------------------------------------------------------------------- service_pins.sh (R6/R7)


def _describe_services(states: dict[str, str | None]) -> dict:
    services, failures = [], []
    for name, status in states.items():
        if status is None:
            failures.append({"arn": f"arn:aws:ecs:{REGION}:{ACCOUNT}:service/dbops/{name}", "reason": "MISSING"})
        else:
            svc = _service(name, _td(f"dbops-{name}", 5), status=status)
            svc["desiredCount"] = {"frontend": 0, "agent-api": 1, "executor": 1, "health-analytics": 3}[name]
            services.append(svc)
    return {"services": services, "failures": failures}


def test_pins_when_all_services_are_active(fakes):
    fakes.on("aws", "ecs describe-services", stdout=_describe_services(dict.fromkeys(SERVICES, "ACTIVE")))
    r = fakes.run("service_pins.sh")
    assert r.returncode == 0, r.stderr
    lines = dict(line.partition("=")[::2] for line in r.stdout.strip().splitlines())
    assert set(lines) == {"serviceTaskDefinitionArns", "serviceDesiredCounts"}
    assert json.loads(lines["serviceTaskDefinitionArns"]) == {n: _td(f"dbops-{n}", 5) for n in SERVICES}
    # fix C1: the counts the services run at now (0 after a failed bootstrap run), not the spec's
    assert json.loads(lines["serviceDesiredCounts"]) == {"frontend": 0, "agent-api": 1, "executor": 1,
                                                         "health-analytics": 3}
    (call,) = fakes.calls("aws")
    assert call[call.index("--cluster") + 1] == CLUSTER


def test_pins_run_a_command_with_the_context(fakes, tmp_path):
    fakes.on("aws", "ecs describe-services", stdout=_describe_services(dict.fromkeys(SERVICES, "ACTIVE")))
    out = tmp_path / "argv.json"
    r = fakes.run("service_pins.sh", "--", sys.executable, "-c",
                  f"import json, sys; json.dump(sys.argv[1:], open({str(out)!r}, 'w'))", "deploy", "--all")
    assert r.returncode == 0, r.stderr
    argv = json.loads(out.read_text())
    assert argv[:2] == ["deploy", "--all"]
    assert argv[2] == "-c" and argv[3].startswith("serviceTaskDefinitionArns={")
    assert argv[4] == "-c" and argv[5].startswith("serviceDesiredCounts={")
    assert len(argv) == 6


def test_bootstrap_runs_a_command_with_bootstrap_only(fakes, tmp_path):
    fakes.on("aws", "ecs describe-services", stdout=_describe_services(dict.fromkeys(SERVICES, None)))
    out = tmp_path / "argv.json"
    r = fakes.run("service_pins.sh", "--", sys.executable, "-c",
                  f"import json, sys; json.dump(sys.argv[1:], open({str(out)!r}, 'w'))")
    assert r.returncode == 0, r.stderr
    assert json.loads(out.read_text()) == ["-c", "bootstrap=true"]


def test_pins_do_not_run_the_command_on_mixed_state(fakes, tmp_path):
    fakes.on("aws", "ecs describe-services", stdout=_describe_services(
        {"frontend": "ACTIVE", "agent-api": None, "executor": None, "health-analytics": None}))
    marker = tmp_path / "ran"
    r = fakes.run("service_pins.sh", "--", "touch", str(marker))
    assert r.returncode == 1 and not marker.exists()


@pytest.mark.parametrize("state", [None, "INACTIVE"])
def test_bootstrap_when_no_service_exists(fakes, state):
    fakes.on("aws", "ecs describe-services", stdout=_describe_services(dict.fromkeys(SERVICES, state)))
    r = fakes.run("service_pins.sh")
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "bootstrap=true"


def test_bootstrap_when_the_cluster_does_not_exist(fakes):
    fakes.on("aws", "ecs describe-services", rc=254,
             stderr="An error occurred (ClusterNotFoundException) when calling the DescribeServices operation\n")
    r = fakes.run("service_pins.sh")
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "bootstrap=true"


def test_other_describe_errors_fail(fakes):
    fakes.on("aws", "ecs describe-services", rc=254, stderr="An error occurred (AccessDeniedException)\n")
    r = fakes.run("service_pins.sh")
    assert r.returncode != 0
    assert "bootstrap" not in r.stdout


def test_mixed_state_fails(fakes):
    fakes.on("aws", "ecs describe-services", stdout=_describe_services(
        {"frontend": "ACTIVE", "agent-api": "ACTIVE", "executor": None, "health-analytics": "DRAINING"}))
    r = fakes.run("service_pins.sh")
    assert r.returncode == 1
    assert r.stdout.strip() == ""
    out = r.stderr
    assert "executor" in out and "health-analytics" in out and "bootstrap" in out


def test_require_pins_refuses_bootstrap(fakes):
    fakes.on("aws", "ecs describe-services", stdout=_describe_services(dict.fromkeys(SERVICES, None)))
    r = fakes.run("service_pins.sh", "--require-pins")
    assert r.returncode == 1
    assert r.stdout.strip() == ""


# --------------------------------------------------------------------------- prepare_context.sh


def test_prepare_context_strips_per_run_keys(fakes, tmp_path):
    infra = tmp_path / "infra"
    infra.mkdir()
    (infra / "cdk.context.json").write_text(json.dumps({
        "vpcId": "vpc-1", "imageTag": "old", "bootstrap": True, "skipNetworkChecks": True,
        "serviceDesiredCounts": {"frontend": 2},
        "serviceTaskDefinitionArns": {"frontend": "x"}, "vpc-provider:account=1:filter.vpc-id=vpc-1": {"a": 1},
    }))
    r = fakes.run("prepare_context.sh", cwd=infra)
    assert r.returncode == 0, r.stderr
    assert json.loads((infra / "cdk.context.json").read_text()) == {
        "vpcId": "vpc-1", "vpc-provider:account=1:filter.vpc-id=vpc-1": {"a": 1}}


def test_prepare_context_fails_without_the_committed_file(fakes, tmp_path):
    r = fakes.run("prepare_context.sh", cwd=tmp_path)
    assert r.returncode == 1
    assert "cdk.context.json" in r.stderr


# --------------------------------------------------------------------------- cdk_diff.sh (fix I3)


def test_cdk_diff_compares_each_stack_with_its_deployed_template(fakes, tmp_path):
    infra = tmp_path / "infra"
    infra.mkdir()
    fakes.on("aws", "cloudformation get-template", "--stack-name DbOpsData",
             rc=254, stderr="An error occurred (ValidationError): Stack with id DbOpsData does not exist\n")
    fakes.on("aws", "cloudformation get-template", stdout={"Resources": {"X": {"Type": "AWS::SNS::Topic"}}})
    # a fake cdk that records its argv and the template it was given
    cdk = fakes.bin / "cdk"
    cdk.write_text(f"#!{sys.executable}\nimport json, sys\nargs = sys.argv[1:]\n"
                   "t = open(args[args.index('--template') + 1]).read()\n"
                   f"open({str(tmp_path / 'cdk.log')!r}, 'a').write(json.dumps([args, t]) + '\\n')\n"
                   "print('diff of', args[-1])\n")
    cdk.chmod(0o755)
    out = tmp_path / "diff.txt"
    r = fakes.run("cdk_diff.sh", str(out), cwd=infra)
    assert r.returncode == 0, r.stdout + r.stderr
    runs = [json.loads(line) for line in (tmp_path / "cdk.log").read_text().splitlines()]
    assert [a[-1] for a, _ in runs] == ["DbOpsEcr", "DbOpsData", "DbOpsAuth", "DbOpsApp", "DbOpsPipeline"]
    for args, template in runs:
        assert args[:3] == ["diff", "--app", "cdk.out"]
        # without it, cdk pulls in the stack's dependencies and refuses a fixed template for several stacks
        assert "--exclusively" in args
        expected = {} if args[-1] == "DbOpsData" else {"Resources": {"X": {"Type": "AWS::SNS::Topic"}}}
        assert json.loads(template) == expected, args[-1]
    text = out.read_text()
    assert "diff of DbOpsPipeline" in text and "not deployed yet" in text
    gets = [c for c in fakes.calls("aws") if c[:2] == ["cloudformation", "get-template"]]
    assert all("--template-stage" in c and "Original" in c for c in gets)


def test_cdk_diff_fails_on_other_errors(fakes, tmp_path):
    fakes.on("aws", "cloudformation get-template", rc=254, stderr="AccessDenied\n")
    r = fakes.run("cdk_diff.sh", str(tmp_path / "d.txt"), cwd=tmp_path)
    assert r.returncode != 0


def test_cdk_diff_shows_cdk_errors_in_the_build_log(fakes, tmp_path):
    fakes.on("aws", "cloudformation get-template", stdout={})
    cdk = fakes.bin / "cdk"
    cdk.write_text(f"#!{sys.executable}\nimport sys\nprint('Can only select one stack')\nsys.exit(1)\n")
    cdk.chmod(0o755)
    r = fakes.run("cdk_diff.sh", str(tmp_path / "d.txt"), cwd=tmp_path)
    assert r.returncode != 0
    assert "Can only select one stack" in r.stderr
    assert "cdk diff failed for DbOpsEcr" in r.stderr


def test_buildspecs_use_a_supported_node():
    import yaml
    for spec in sorted((Path(__file__).parents[1] / "buildspecs").glob("*.yml")):
        runtimes = yaml.safe_load(spec.read_text())["phases"].get("install", {}).get("runtime-versions", {})
        if "nodejs" in runtimes:
            assert int(runtimes["nodejs"]) >= 22, spec.name  # Node 20 is end of life

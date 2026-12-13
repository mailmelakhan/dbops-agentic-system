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


# --------------------------------------------------------------------------- still_latest.sh


def test_still_latest_passes_on_same_sha(fakes):
    fakes.on("git", "ls-remote", stdout=f"{SHA}\trefs/heads/main\n")
    r = fakes.run("still_latest.sh", SHA)
    assert r.returncode == 0, r.stderr
    assert fakes.calls("git") == [["ls-remote", "https://github.com/mailmelakhan/dbops-agentic-system",
                                   "refs/heads/main"]]


def test_still_latest_fails_when_head_moved(fakes):
    fakes.on("git", "ls-remote", stdout=f"{NEW_SHA}\trefs/heads/main\n")
    r = fakes.run("still_latest.sh", SHA)
    assert r.returncode == 1
    assert f"superseded by {NEW_SHA}" in r.stdout + r.stderr


def test_still_latest_fails_when_head_unreadable(fakes):
    fakes.on("git", "ls-remote", rc=128, stderr="fatal: could not read from remote\n")
    r = fakes.run("still_latest.sh", SHA)
    assert r.returncode != 0
    assert fakes.run("still_latest.sh").returncode != 0  # no sha given


def test_still_latest_fails_on_empty_head(fakes):
    fakes.on("git", "ls-remote", stdout="")
    r = fakes.run("still_latest.sh", SHA)
    assert r.returncode == 1
    assert "superseded" not in r.stdout + r.stderr


# --------------------------------------------------------------------------- run_migrate.sh


@pytest.mark.parametrize("code", [0, 3])
def test_run_migrate_propagates_exit_code(fakes, code):
    fakes.on("aws", "cloudformation describe-stacks", stdout=_describe_stacks())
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
    fakes.on("aws", "ecs run-task", stdout=_run_task_ok())
    fakes.on("aws", "ecs describe-tasks", stdout=_task("STOPPED", "migrate", None, reason="CannotPullContainerError"))
    r = fakes.run("run_migrate.sh")
    assert r.returncode == 1
    assert "CannotPullContainerError" in r.stdout + r.stderr


def test_run_migrate_fails_when_run_task_reports_failures(fakes):
    fakes.on("aws", "cloudformation describe-stacks", stdout=_describe_stacks())
    fakes.on("aws", "ecs run-task", stdout={"tasks": [], "failures": [{"reason": "RESOURCE:ENI"}]})
    r = fakes.run("run_migrate.sh")
    assert r.returncode == 1
    assert "RESOURCE:ENI" in r.stdout + r.stderr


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


# --------------------------------------------------------------------------- service_pins.sh (R6/R7)


def _describe_services(states: dict[str, str | None]) -> dict:
    services, failures = [], []
    for name, status in states.items():
        if status is None:
            failures.append({"arn": f"arn:aws:ecs:{REGION}:{ACCOUNT}:service/dbops/{name}", "reason": "MISSING"})
        else:
            services.append(_service(name, _td(f"dbops-{name}", 5), status=status))
    return {"services": services, "failures": failures}


def test_pins_when_all_services_are_active(fakes):
    fakes.on("aws", "ecs describe-services", stdout=_describe_services(dict.fromkeys(SERVICES, "ACTIVE")))
    r = fakes.run("service_pins.sh")
    assert r.returncode == 0, r.stderr
    key, _, value = r.stdout.strip().partition("=")
    assert key == "serviceTaskDefinitionArns"
    assert json.loads(value) == {n: _td(f"dbops-{n}", 5) for n in SERVICES}
    (call,) = fakes.calls("aws")
    assert call[call.index("--cluster") + 1] == CLUSTER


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

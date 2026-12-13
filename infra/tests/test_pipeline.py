"""DbOpsPipeline (deployment design §6, §6.1, §9; rulings R6/R7): a plain CodePipeline V2 in QUEUED mode whose every
deploy, including its own update, comes after the manual approval."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from aws_cdk.assertions import Template
from dbops_infra.context import DbOpsContext
from dbops_infra.main import build_stacks
from infra_fakes import ACCOUNT, REGION, make_app

REPO = Path(__file__).parents[2]
STAGES = ["Source", "Test", "Build", "Approve", "StillLatest", "DeployInfra", "Migrate", "DeployServices", "RePin",
          "Smoke"]
PRE_APPROVAL = STAGES[: STAGES.index("Approve")]
# A CodeBuild step that runs any of these deploys or changes running infrastructure.
MUTATING = re.compile(
    r"cdk deploy|ecs (update-service|run-task|start-task|create-service|delete-service|register-task-definition)"
    r"|run_migrate\.sh|deploy_services\.sh|smoke\.sh|cloudformation (create|update|delete|deploy|execute)"
)
# Actions that may only be granted to post-approval projects.
DEPLOY_ACTIONS = {"ecs:RunTask", "ecs:UpdateService", "iam:PassRole", "sns:Publish"}


@pytest.fixture(scope="module")
def stacks():
    app = make_app()
    return build_stacks(app, DbOpsContext.from_app(app))


@pytest.fixture(scope="module")
def template(stacks) -> Template:
    return Template.from_stack(stacks["pipeline"])


# --------------------------------------------------------------------------- helpers


def _pipeline(t: Template) -> dict:
    (props,) = [r["Properties"] for r in t.find_resources("AWS::CodePipeline::Pipeline").values()]
    return props


def _stage(t: Template, name: str) -> dict:
    return next(s for s in _pipeline(t)["Stages"] if s["Name"] == name)


def _projects(t: Template) -> dict[str, dict]:
    return {lid: r["Properties"] for lid, r in t.find_resources("AWS::CodeBuild::Project").items()}


def _project_of(t: Template, action: dict) -> dict:
    return _projects(t)[action["Configuration"]["ProjectName"]["Ref"]]


def _buildspec_path(project: dict) -> str:
    return project["Source"]["BuildSpec"]


def _runs(project: dict) -> str:
    """The text a CodeBuild project runs: its buildspec plus every infra/scripts/*.sh that buildspec calls."""
    spec = (REPO / _buildspec_path(project)).read_text()
    scripts = sorted(set(re.findall(r"infra/scripts/[\w-]+\.sh|scripts/[\w-]+\.sh", spec)))
    texts = [spec]
    for s in scripts:
        path = REPO / (s if s.startswith("infra/") else f"infra/{s}")
        texts.append(path.read_text())
        if "lib.sh" in path.read_text():
            texts.append((REPO / "infra/scripts/lib.sh").read_text())
    return "\n".join(texts)


def _codebuild_actions(t: Template, stage: str) -> list[dict]:
    return [a for a in _stage(t, stage)["Actions"] if a["ActionTypeId"]["Provider"] == "CodeBuild"]


def _stage_project(t: Template, stage: str) -> dict:
    (action,) = _codebuild_actions(t, stage)
    return _project_of(t, action)


def _role_statements(t: Template, project: dict) -> list[dict]:
    role_lid = project["ServiceRole"]["Fn::GetAtt"][0]
    out = []
    for p in t.find_resources("AWS::IAM::Policy").values():
        if {"Ref": role_lid} in p["Properties"]["Roles"]:
            out += p["Properties"]["PolicyDocument"]["Statement"]
    return out


def _actions(statement: dict) -> list[str]:
    a = statement["Action"]
    return [a] if isinstance(a, str) else a


def _resources(statement: dict) -> list:
    r = statement["Resource"]
    return r if isinstance(r, list) else [r]


def _env(project: dict) -> dict:
    return {e["Name"]: e["Value"] for e in project["Environment"].get("EnvironmentVariables", [])}


# --------------------------------------------------------------------------- shape


def test_stage_order_exact(template):
    assert [s["Name"] for s in _pipeline(template)["Stages"]] == STAGES


def test_mode_queued(template):
    p = _pipeline(template)
    assert p["ExecutionMode"] == "QUEUED"
    assert p["PipelineType"] == "V2"


def test_source_main_branch(template):
    (action,) = _stage(template, "Source")["Actions"]
    assert action["ActionTypeId"] == {"Category": "Source", "Owner": "AWS", "Provider": "CodeStarSourceConnection",
                                      "Version": "1"}
    cfg = action["Configuration"]
    assert cfg["FullRepositoryId"] == "mailmelakhan/dbops-agentic-system"
    assert cfg["BranchName"] == "main"
    (conn_lid,) = template.find_resources("AWS::CodeConnections::Connection", {"Properties": {"ProviderType": "GitHub"}})
    assert cfg["ConnectionArn"] == {"Fn::GetAtt": [conn_lid, "ConnectionArn"]}
    assert action["Namespace"] == "SourceVariables"
    use = [st for p in template.find_resources("AWS::IAM::Policy").values()
           for st in p["Properties"]["PolicyDocument"]["Statement"] if "UseConnection" in json.dumps(st["Action"])]
    assert {a for st in use for a in _actions(st)} == {"codestar-connections:UseConnection",
                                                       "codeconnections:UseConnection"}
    assert all(st["Resource"] == {"Fn::GetAtt": [conn_lid, "ConnectionArn"]} for st in use)


def test_no_deploy_before_approve(template):
    stages = _pipeline(template)["Stages"]
    approve_at = [s["Name"] for s in stages].index("Approve")
    (approval,) = stages[approve_at]["Actions"]
    assert approval["ActionTypeId"]["Category"] == "Approval"
    for stage in stages[:approve_at]:
        for action in stage["Actions"]:
            assert action["ActionTypeId"]["Category"] in ("Source", "Build", "Test"), (stage["Name"], action["Name"])
            if action["ActionTypeId"]["Provider"] == "CodeBuild":
                project = _project_of(template, action)
                assert not MUTATING.search(_runs(project)), (stage["Name"], _buildspec_path(project))
                # IAM, not the buildspec, is the real boundary: a commit's own code runs in Test and Build.
                for st in _role_statements(template, project):
                    assert not DEPLOY_ACTIONS & set(_actions(st)), (stage["Name"], st)
                    assert not any(a.startswith("cloudformation:") for a in _actions(st)), (stage["Name"], st)
                    if "sts:AssumeRole" in _actions(st):
                        assert all("lookup-role" in json.dumps(r) for r in _resources(st)), (stage["Name"], st)
    # every deploying step is after the approval
    deploying = {s["Name"] for s in stages for a in s["Actions"] if a["ActionTypeId"]["Provider"] == "CodeBuild"
                 and MUTATING.search(_runs(_project_of(template, a)))}
    assert deploying == {"DeployInfra", "Migrate", "DeployServices", "RePin", "Smoke"}


# --------------------------------------------------------------------------- stages


def test_test_stage_has_postgres_and_cdk_tests(template):
    project = _stage_project(template, "Test")
    spec = _runs(project)
    assert "postgres:16" in spec
    assert "DBOPS_TEST_PG_URL=postgresql+psycopg://" in spec
    for cmd in ("uv sync", "uv run ruff check .", "uv run pytest -q"):
        assert cmd in spec, cmd
    # the CDK assertion tests (and these script tests) run as part of `uv run pytest -q`
    pyproject = (REPO / "pyproject.toml").read_text()
    assert '"infra/tests"' in pyproject.split("testpaths", 1)[1].split("\n", 1)[0]
    assert project["Environment"]["PrivilegedMode"] is True  # docker run postgres


def test_privileged_only_where_docker_is_needed(template):
    for stage in ("Test", "Build"):
        assert _stage_project(template, stage)["Environment"]["PrivilegedMode"] is True, stage
    for stage in ("StillLatest", "DeployInfra", "Migrate", "DeployServices", "RePin", "Smoke"):
        assert not _stage_project(template, stage)["Environment"].get("PrivilegedMode"), stage


def test_build_pushes_four_images_tagged_with_the_sha_and_saves_the_diff(template):
    spec = _runs(_stage_project(template, "Build"))
    for name in ("frontend", "agent-api", "executor", "health-analytics"):
        assert f"dbops/{name}" in spec or name in spec
    assert "docker build" in spec and "docker push" in spec
    assert "$CODEBUILD_RESOLVED_SOURCE_VERSION" in spec
    assert re.search(r"cdk diff .*-c imageTag=", spec)
    assert "--method template" in spec  # the read-only lookup role, never the deploy role
    (action,) = _codebuild_actions(template, "Build")
    assert action["Namespace"] == "BuildVariables"
    assert [o["Name"] for o in action["OutputArtifacts"]] == ["CdkDiff"]


def test_approve_message_links_the_diff(template):
    (approval,) = _stage(template, "Approve")["Actions"]
    cfg = approval["Configuration"]
    assert cfg["ExternalEntityLink"] == "#{BuildVariables.DIFF_URL}"
    assert "#{SourceVariables.CommitId}" in cfg["CustomData"]
    assert "#{BuildVariables.COMMIT_AUTHOR}" in cfg["CustomData"]
    assert "#{BuildVariables.COMMIT_TITLE}" in cfg["CustomData"]


def test_still_latest_runs_the_script_with_the_run_sha(template):
    (action,) = _codebuild_actions(template, "StillLatest")
    spec = _runs(_project_of(template, action))
    assert 'still_latest.sh "$COMMIT_SHA"' in spec
    env = {e["name"]: e["value"] for e in json.loads(action["Configuration"]["EnvironmentVariables"])}
    assert env["COMMIT_SHA"] == "#{SourceVariables.CommitId}"


def test_every_codebuild_action_gets_the_run_sha(template):
    for stage in STAGES[1:]:
        for action in _codebuild_actions(template, stage):
            env = {e["name"]: e["value"] for e in json.loads(action["Configuration"]["EnvironmentVariables"])}
            assert env["COMMIT_SHA"] == "#{SourceVariables.CommitId}", stage


def test_deploy_infra_deploys_all_stacks_with_pins_or_bootstrap(template):
    spec = _runs(_stage_project(template, "DeployInfra"))
    assert re.search(r'cdk deploy --all -c imageTag="\$COMMIT_SHA" -c "\$PIN_CONTEXT" --require-approval never', spec)
    assert "service_pins.sh" in spec and "prepare_context.sh" in spec


def test_repin_redeploys_dbopsapp_with_the_running_revisions(template):
    spec = _runs(_stage_project(template, "RePin"))
    assert "service_pins.sh --require-pins" in spec
    assert re.search(r'cdk deploy DbOpsApp --exclusively -c imageTag="\$COMMIT_SHA" -c "\$PIN_CONTEXT"', spec)


def test_migrate_deploy_services_and_smoke_run_their_scripts(template):
    assert "run_migrate.sh" in _runs(_stage_project(template, "Migrate"))
    assert "deploy_services.sh" in _runs(_stage_project(template, "DeployServices"))
    assert "smoke.sh" in _runs(_stage_project(template, "Smoke"))


def test_smoke_environment(template):
    env = _env(_stage_project(template, "Smoke"))
    assert env["OPS_TOPIC_ARN"] == f"arn:aws:sns:{REGION}:{ACCOUNT}:dbops-ops-alerts"
    assert env["COGNITO_HOST"] == f"dbops-{ACCOUNT}.auth.{REGION}.amazoncognito.com"
    assert env["DBOPS_PUBLIC_HOST"] == ""  # no certificate in the default context: the ALB check is skipped


def test_smoke_public_host_follows_the_context():
    app = make_app(certificateArn=f"arn:aws:acm:{REGION}:{ACCOUNT}:certificate/abc", lbDnsName="lb.example.com")
    t = Template.from_stack(build_stacks(app, DbOpsContext.from_app(app))["pipeline"])
    assert _env(_stage_project(t, "Smoke"))["DBOPS_PUBLIC_HOST"] == "lb.example.com"
    app = make_app(domainName="dbops.example.com", hostedZoneId="Z123ABC")
    t = Template.from_stack(build_stacks(app, DbOpsContext.from_app(app))["pipeline"])
    assert _env(_stage_project(t, "Smoke"))["DBOPS_PUBLIC_HOST"] == "dbops.example.com"


def test_no_codebuild_project_in_a_public_subnet(template):
    # None needs the VPC (they call AWS APIs, GitHub and the public load balancer); the smoke probe of the
    # services runs as a one-off Fargate task in appSubnetIds instead.
    for lid, project in _projects(template).items():
        assert "VpcConfig" not in project, lid


# --------------------------------------------------------------------------- IAM


STAR_RESOURCE_OK = {
    "ecr:GetAuthorizationToken",  # account-level
    "ec2:DescribeSubnets",  # the synth-time network checks (checks.py); Describe* takes no resource
    "ec2:DescribeRouteTables",
    "ecs:ListTasks",  # scoped by the ecs:cluster condition instead
}


def test_codebuild_iam_least_privilege(template):
    for lid, project in _projects(template).items():
        for st in _role_statements(template, project):
            assert not any(a == "*" or a.endswith(":*") for a in _actions(st)), (lid, st)
            if "*" in _resources(st):
                assert set(_actions(st)) <= STAR_RESOURCE_OK, (lid, st)
                if "ecs:ListTasks" in _actions(st):
                    assert "ecs:cluster" in json.dumps(st["Condition"]), (lid, st)


def _all_actions(t: Template, stage: str) -> set[str]:
    return {a for st in _role_statements(t, _stage_project(t, stage)) for a in _actions(st)}


def test_only_deploy_stages_can_assume_the_cdk_deploy_role(template):
    for stage in (s for s in STAGES[1:] if s != "Approve"):
        statements = _role_statements(template, _stage_project(template, stage))
        assumes = json.dumps([st["Resource"] for st in statements if "sts:AssumeRole" in _actions(st)])
        assert ("deploy-role" in assumes) == (stage in ("DeployInfra", "RePin")), stage


def test_per_stage_grants(template):
    assert _all_actions(template, "StillLatest") & {"ecs:DescribeServices", "sts:AssumeRole"} == set()
    assert {"ecs:RunTask", "ecs:DescribeTasks", "iam:PassRole", "cloudformation:DescribeStacks"} <= _all_actions(
        template, "Migrate")
    assert "ecs:UpdateService" not in _all_actions(template, "Migrate")
    assert {"ecs:UpdateService", "ecs:DescribeServices"} <= _all_actions(template, "DeployServices")
    assert "ecs:RunTask" not in _all_actions(template, "DeployServices")
    assert {"ecs:RunTask", "sns:Publish", "ecs:ListTasks"} <= _all_actions(template, "Smoke")
    assert "ecr:PutImage" in _all_actions(template, "Build")


def test_run_task_and_pass_role_are_scoped(template):
    for stage, family in (("Migrate", "dbops-migrate"), ("Smoke", "dbops-smoke")):
        for st in _role_statements(template, _stage_project(template, stage)):
            text = json.dumps(st)
            if "ecs:RunTask" in _actions(st):
                assert f"task-definition/{family}:*" in text and "ecs:cluster" in text, stage
            if "iam:PassRole" in _actions(st):
                assert "role/DbOpsApp-*" in text and "ecs-tasks.amazonaws.com" in text, stage

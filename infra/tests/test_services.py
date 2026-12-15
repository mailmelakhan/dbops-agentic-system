"""DbOpsApp (services part): the cluster, the four Fargate services, the migrate task definition, task roles,
secrets and log groups (deployment design §5.1-§5.3, login design §5.4 and §7)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from aws_cdk.assertions import Template
from dbops_infra.context import DbOpsContext
from dbops_infra.main import build_stacks, main
from dbops_infra.policies import COGNITO_ADMIN_ACTIONS, policy_document
from infra_fakes import ACCOUNT, PINNED_ARNS, QUEUE_URL, REGION, TOPIC_ARN, make_app

REPO = Path(__file__).parents[2]
SERVICES = ("frontend", "agent-api", "executor", "health-analytics")
BACKENDS = ("agent-api", "executor", "health-analytics")
POLICY_DIRS = {"agent-api": "agent_api", "executor": "executor", "health-analytics": "health_analytics"}
SIZES = {  # name -> (desired, cpu, memory)
    "frontend": (2, "512", "1024"),
    "agent-api": (1, "1024", "2048"),
    "executor": (1, "512", "1024"),
    "health-analytics": (1, "512", "1024"),
}


@pytest.fixture(scope="module")
def built():
    app = make_app()
    stacks = build_stacks(app, DbOpsContext.from_app(app))
    return stacks, Template.from_stack(stacks["app"])


@pytest.fixture(scope="module")
def template(built) -> Template:
    return built[1]


# --------------------------------------------------------------------------- helpers


def _task_defs(t: Template) -> dict[str, dict]:
    """family -> task definition properties."""
    return {r["Properties"]["Family"]: r["Properties"] for r in t.find_resources("AWS::ECS::TaskDefinition").values()}


def _task_def(t: Template, service: str) -> dict:
    return _task_defs(t)[f"dbops-{service}"]


def _container(t: Template, service: str) -> dict:
    (container,) = _task_def(t, service)["ContainerDefinitions"]
    return container


def _env(t: Template, service: str) -> dict:
    return {e["Name"]: e["Value"] for e in _container(t, service).get("Environment", [])}


def _secrets(t: Template, service: str) -> dict:
    return {s["Name"]: s["ValueFrom"] for s in _container(t, service).get("Secrets", [])}


def _services(t: Template) -> dict[str, tuple[str, dict]]:
    """service name -> (logical id, resource)."""
    return {r["Properties"]["ServiceName"]: (lid, r) for lid, r in t.find_resources("AWS::ECS::Service").items()}


def _role_logical_id(t: Template, service: str) -> str:
    ref = _task_def(t, service)["TaskRoleArn"]
    return ref["Fn::GetAtt"][0]


def _role(t: Template, service: str) -> dict:
    return t.find_resources("AWS::IAM::Role")[_role_logical_id(t, service)]["Properties"]


def _policies_on_role(t: Template, logical_id: str) -> list[dict]:
    """Every statement that reaches a role: inline policies plus AWS::IAM::Policy resources attached to it."""
    role = t.find_resources("AWS::IAM::Role")[logical_id]["Properties"]
    statements = [s for p in role.get("Policies", []) for s in p["PolicyDocument"]["Statement"]]
    for res in t.find_resources("AWS::IAM::Policy").values():
        if {"Ref": logical_id} in res["Properties"].get("Roles", []):
            statements += res["Properties"]["PolicyDocument"]["Statement"]
    return statements


def _as_list(value) -> list:
    return value if isinstance(value, list) else [value]


def _canonical(statements: list[dict]) -> list[str]:
    out = []
    for s in statements:
        c = dict(s)
        c["Action"] = sorted(_as_list(c["Action"]))
        c["Resource"] = sorted(json.dumps(r, sort_keys=True) for r in _as_list(c["Resource"]))
        out.append(json.dumps(c, sort_keys=True))
    return sorted(out)


def _file_statements(service: str) -> list[dict]:
    text = (REPO / "services" / POLICY_DIRS[service] / "iam-policy.json").read_text()
    text = text.replace("HOME_REGION", REGION).replace("ACCOUNT_ID", ACCOUNT)
    return json.loads(text)["Statement"]


# --------------------------------------------------------------------------- sizes and deployments


def test_service_sizes(template):
    services = _services(template)
    assert set(services) == set(SERVICES)
    for name, (desired, cpu, memory) in SIZES.items():
        assert services[name][1]["Properties"]["DesiredCount"] == desired, name
        td = _task_def(template, name)
        assert (td["Cpu"], td["Memory"]) == (cpu, memory), name
        assert td["RequiresCompatibilities"] == ["FARGATE"]
        props = services[name][1]["Properties"]
        assert props["LaunchType"] == "FARGATE"
        assert props["NetworkConfiguration"]["AwsvpcConfiguration"]["AssignPublicIp"] == "DISABLED"
        assert props["NetworkConfiguration"]["AwsvpcConfiguration"]["Subnets"] == ["subnet-0b010000", "subnet-0b020000"]


def test_executor_desired_1_min0_max100(template):
    props = _services(template)["executor"][1]["Properties"]
    assert props["DesiredCount"] == 1
    assert props["DeploymentConfiguration"]["MinimumHealthyPercent"] == 0
    assert props["DeploymentConfiguration"]["MaximumPercent"] == 100
    # it reports 503 while it waits for the old task's singleton lock
    assert _container(template, "executor")["HealthCheck"]["StartPeriod"] == 120


def test_circuit_breaker_rollback_all(template):
    for name, (_lid, res) in _services(template).items():
        breaker = res["Properties"]["DeploymentConfiguration"]["DeploymentCircuitBreaker"]
        assert breaker == {"Enable": True, "Rollback": True}, name


def test_container_health_checks(template):
    for name in BACKENDS:
        c = _container(template, name)
        assert c["PortMappings"][0]["ContainerPort"] == 8000
        cmd = " ".join(c["HealthCheck"]["Command"])
        assert "http://localhost:8000/healthz" in cmd and "urllib" in cmd, name
    fe = _container(template, "frontend")
    assert fe["PortMappings"][0]["ContainerPort"] == 8501
    assert "http://localhost:8501/_stcore/health" in " ".join(fe["HealthCheck"]["Command"])
    # the image's CMD runs the preflight before Streamlit; it must not be overridden
    assert "Command" not in fe and "EntryPoint" not in fe


def test_images_use_image_tag(template):
    for name in SERVICES:
        image = json.dumps(_container(template, name)["Image"])
        repo = name.title().replace("-", "") + "Repo"  # DbOpsEcr's construct ID for dbops/<name>
        assert ":abc123" in image and f"PublishOutputRef{repo}" in image, name


def test_image_tag_required():
    app = make_app(imageTag=None)
    with pytest.raises(ValueError, match="imageTag"):
        build_stacks(app, DbOpsContext.from_app(app))


def test_health_alerts_inputs_required():
    app = make_app(healthAlertsTopicArn=None)
    with pytest.raises(ValueError, match="healthAlertsTopicArn"):
        build_stacks(app, DbOpsContext.from_app(app))
    app = make_app(dbopsAwsRegions=[REGION, "us-east-1"])
    with pytest.raises(ValueError, match="healthAlertsQueueUrls.*us-east-1"):
        build_stacks(app, DbOpsContext.from_app(app))


# --------------------------------------------------------------------------- IAM


@pytest.mark.parametrize("service", BACKENDS)
def test_task_role_matches_policy_file(template, service):
    statements = _policies_on_role(template, _role_logical_id(template, service))
    if service == "executor":
        statements = [s for s in statements if not any(a.startswith("cognito-idp:") for a in _as_list(s["Action"]))]
    assert _canonical(statements) == _canonical(_file_statements(service))


def test_policy_document_substitutes_placeholders():
    app = make_app()
    ctx = DbOpsContext.from_app(app)
    rendered = json.dumps(policy_document("health-analytics", ctx).to_json())
    assert "HOME_REGION" not in rendered and "ACCOUNT_ID" not in rendered
    assert f"arn:aws:sns:{REGION}:{ACCOUNT}:dbops-health-alerts" in rendered


def test_frontend_role_has_no_policies(template):
    lid = _role_logical_id(template, "frontend")
    assert _policies_on_role(template, lid) == []
    assert "ManagedPolicyArns" not in _role(template, "frontend")


def _rds_writes(actions: list[str]) -> list[str]:
    return [a for a in actions if a.startswith("rds:") and not a.startswith(("rds:Describe", "rds:List"))]


def test_only_executor_has_cognito_and_rds_writes(template):
    for service in SERVICES:
        actions = [a for s in _policies_on_role(template, _role_logical_id(template, service))
                   for a in _as_list(s["Action"])]
        cognito = [a for a in actions if a.startswith("cognito-idp:")]
        if service == "executor":
            assert cognito and _rds_writes(actions), service
        else:
            assert not cognito and not _rds_writes(actions), service
    # the migrate task needs no AWS API at all
    migrate_role = _task_defs(template)["dbops-migrate"]["TaskRoleArn"]["Fn::GetAtt"][0]
    assert _policies_on_role(template, migrate_role) == []


def test_no_star_actions(template):
    for service in SERVICES:
        for s in _policies_on_role(template, _role_logical_id(template, service)):
            for action in _as_list(s["Action"]):
                assert action != "*" and not action.endswith(":*"), (service, action)


def test_cognito_actions_exact_on_pool_arn(built, template):
    stacks, _ = built
    statements = [s for s in _policies_on_role(template, _role_logical_id(template, "executor"))
                  if any(a.startswith("cognito-idp:") for a in _as_list(s["Action"]))]
    assert len(statements) == 1
    (s,) = statements
    assert sorted(_as_list(s["Action"])) == sorted(f"cognito-idp:{a}" for a in COGNITO_ADMIN_ACTIONS)
    assert sorted(COGNITO_ADMIN_ACTIONS) == sorted([
        "AdminCreateUser", "AdminAddUserToGroup", "AdminRemoveUserFromGroup", "AdminUserGlobalSignOut",
        "AdminDisableUser", "AdminEnableUser", "AdminResetUserPassword", "AdminDeleteSoftwareToken", "ListUsers",
        "ListUsersInGroup", "AdminGetUser", "AdminListGroupsForUser",
    ])
    assert s["Effect"] == "Allow" and "Condition" not in s
    (resource,) = _as_list(s["Resource"])
    # a (weak) cross-stack reference to the user pool's ARN in DbOpsAuth
    auth = stacks["auth"]
    pool_lid = auth.get_logical_id(auth.pool.node.default_child)
    assert resource["Fn::GetStackOutput"]["StackName"] == "DbOpsAuth"
    assert resource["Fn::GetStackOutput"]["OutputName"].startswith(f"PublishOutputFnGetAtt{pool_lid}Arn")


# --------------------------------------------------------------------------- environment and secrets

SECRET_NAMES = {"LLM_API_KEY", "DB_USER", "DB_PASSWORD", "DBOPS_INTERNAL_TOKEN"}
LLM_SECRET = "dbops/llm-api-key"


def test_secrets_are_ecs_secrets_not_env(template):
    for service in (*SERVICES, "migrate"):
        env = _env(template, service)
        assert not SECRET_NAMES & set(env), service
        assert not [k for k in env if "PASSWORD" in k or "TOKEN" in k or k.endswith("API_KEY")], service
    expected = {
        "frontend": set(),
        # the LLM config secret is read live by agent-api's task role, not injected (LLM config secret design)
        "agent-api": {"DB_USER", "DB_PASSWORD", "DBOPS_INTERNAL_TOKEN"},
        "executor": {"DB_USER", "DB_PASSWORD"},
        "health-analytics": {"DB_USER", "DB_PASSWORD", "DBOPS_INTERNAL_TOKEN"},
        "migrate": {"DB_USER", "DB_PASSWORD"},
    }
    for service, names in expected.items():
        secrets = _secrets(template, service)
        assert set(secrets) == names, service
        if names:
            assert json.dumps(secrets["DB_USER"]).endswith(':username::"]]}')
            assert json.dumps(secrets["DB_PASSWORD"]).endswith(':password::"]]}')
    # one generated internal token, shared by agent-api and health-analytics only
    assert _secrets(template, "agent-api")["DBOPS_INTERNAL_TOKEN"] == \
        _secrets(template, "health-analytics")["DBOPS_INTERNAL_TOKEN"]
    generated = [r for r in template.find_resources("AWS::SecretsManager::Secret").values()
                 if "GenerateSecretString" in r["Properties"]]
    assert len(generated) == 1


def test_execution_roles_read_only_their_own_secrets(built, template):
    stacks, _ = built
    data = stacks["data"]
    db_secret_lid = data.get_logical_id(data.db_secret.node.default_child)
    token_lid = next(lid for lid, r in template.find_resources("AWS::SecretsManager::Secret").items()
                     if "GenerateSecretString" in r["Properties"])
    for service in (*SERVICES, "migrate"):
        exec_lid = _task_def(template, service)["ExecutionRoleArn"]["Fn::GetAtt"][0]
        text = json.dumps(_policies_on_role(template, exec_lid))
        assert (token_lid in text) == (service in ("agent-api", "health-analytics")), service
        # agent-api's execution role keeps its read for one release: the revision a rollback or a task replacement
        # before DeployServices starts still injects LLM_API_KEY from the secret (remove in the next release)
        assert (LLM_SECRET in text) == (service == "agent-api"), service
        # the RDS secret (a weak cross-stack reference to DbOpsData's secret): DB clients only, never the frontend
        assert (db_secret_lid in text) == (service != "frontend"), service


def test_frontend_gets_no_internal_or_service_token(template):
    fe = {**_env(template, "frontend"), **_secrets(template, "frontend")}
    assert "DBOPS_INTERNAL_TOKEN" not in fe and "DBOPS_SERVICE_TOKEN" not in fe
    for service in (*SERVICES, "migrate"):
        assert "DBOPS_SERVICE_TOKEN" not in {**_env(template, service), **_secrets(template, service)}, service
        assert "DBOPS_USERS_FILE" not in _env(template, service), service
        assert not any(k.endswith("AWS_PROFILE") for k in _env(template, service)), service
    assert {
        "AGENT_API_URL": "http://agent-api:8000",
        "EXECUTOR_URL": "http://executor:8000",
        "HEALTH_URL": "http://health-analytics:8000",
    }.items() <= _env(template, "frontend").items()


def test_auth_mode_cognito_everywhere(built, template):
    stacks, _ = built
    auth = stacks["auth"]
    pool_lid = auth.get_logical_id(auth.pool.node.default_child)
    client_lid = auth.get_logical_id(auth.client.node.default_child)
    for service in SERVICES:
        env = _env(template, service)
        assert env["AUTH_MODE"] == "cognito", service
        assert env["COGNITO_REGION"] == REGION, service
        assert pool_lid in json.dumps(env["COGNITO_USER_POOL_ID"]), service
        assert client_lid in json.dumps(env["COGNITO_APP_CLIENT_ID"]), service


def test_service_environment(template):
    agent = _env(template, "agent-api")
    assert agent["HEALTH_URL"] == "http://health-analytics:8000"
    assert agent["LLM_SECRET_ID"] == LLM_SECRET
    assert "LLM_MODEL" not in agent
    assert agent["DBOPS_AWS_REGIONS"] == REGION
    health = _env(template, "health-analytics")
    assert health["HEALTH_ALERTS_QUEUE_URLS"] == f"{REGION}={QUEUE_URL}"
    assert health["HEALTH_ALERTS_TOPIC_ARN"] == TOPIC_ARN
    for service in BACKENDS:
        env = _env(template, service)
        assert env["DB_NAME"] == "dbops" and env["DB_PORT"] and env["DB_HOST"], service
        assert env["DBOPS_SCOPE_TAG_KEY"] == "dbops:managed" and env["DBOPS_SCOPE_TAG_VALUE"] == "true"
        assert "DATABASE_URL" not in env
    assert not {"DB_HOST", "DB_NAME", "DB_PORT"} & set(_env(template, "frontend"))


def test_migrate_task_definition(built, template):
    stacks, _ = built
    td = _task_defs(template)["dbops-migrate"]
    (c,) = td["ContainerDefinitions"]
    assert c["Command"] == ["dbops-migrate"]
    image = json.dumps(c["Image"])
    assert image == json.dumps(_container(template, "agent-api")["Image"]) and ":abc123" in image
    assert set(_env(template, "migrate")) == {"DB_HOST", "DB_PORT", "DB_NAME"}
    assert set(_secrets(template, "migrate")) == {"DB_USER", "DB_PASSWORD"}
    # its security group is allowed into Postgres (the rule lives in DbOpsApp, remote_rule)
    app_stack = stacks["app"]
    migrate_sg = app_stack.get_logical_id(app_stack.migrate_security_group.node.default_child)
    ingress = [r["Properties"] for r in template.find_resources("AWS::EC2::SecurityGroupIngress").values()]
    assert any(r["FromPort"] == 5432 and migrate_sg in json.dumps(r["SourceSecurityGroupId"]) for r in ingress)


def test_db_access_only_for_db_clients(built, template):
    stacks, _ = built
    app_stack = stacks["app"]
    ingress = [r["Properties"] for r in template.find_resources("AWS::EC2::SecurityGroupIngress").values()]
    pg_sources = {json.dumps(r["SourceSecurityGroupId"]) for r in ingress if r["FromPort"] == 5432}
    expected = {
        json.dumps(app_stack.resolve(sg.security_group_id))
        for sg in (*(app_stack.security_groups[s] for s in BACKENDS), app_stack.migrate_security_group)
    }
    assert pg_sources == expected


def test_service_connect_names(template):
    (cluster,) = template.find_resources("AWS::ECS::Cluster").values()
    assert cluster["Properties"]["ServiceConnectDefaults"]["Namespace"]
    (ns,) = template.find_resources("AWS::ServiceDiscovery::HttpNamespace").values()
    assert ns["Properties"]["Name"] == "dbops"
    services = _services(template)
    for name in BACKENDS:
        sc = services[name][1]["Properties"]["ServiceConnectConfiguration"]
        assert sc["Enabled"] is True
        (entry,) = sc["Services"]
        assert entry["DiscoveryName"] == name
        assert entry["ClientAliases"] == [{"DnsName": name, "Port": 8000}]
    fe = services["frontend"][1]["Properties"]["ServiceConnectConfiguration"]
    assert fe["Enabled"] is True and not fe.get("Services")


def test_backend_ingress_only_from_callers(built, template):
    stacks, _ = built
    app_stack = stacks["app"]
    sg_id = {s: json.dumps(app_stack.resolve(app_stack.security_groups[s].security_group_id)) for s in SERVICES}
    smoke = json.dumps(app_stack.resolve(app_stack.smoke_security_group.security_group_id))
    on_8000: dict[str, set[str]] = {s: set() for s in BACKENDS}
    for r in template.find_resources("AWS::EC2::SecurityGroupIngress").values():
        p = r["Properties"]
        if p["FromPort"] == 8000:
            target = next(s for s in BACKENDS if json.dumps(p["GroupId"]) == sg_id[s])
            on_8000[target].add(json.dumps(p["SourceSecurityGroupId"]))
    assert on_8000 == {  # plus the pipeline's smoke probe (smoke.sh) on every backend
        "agent-api": {sg_id["frontend"], smoke},
        "executor": {sg_id["frontend"], smoke},
        "health-analytics": {sg_id["frontend"], sg_id["agent-api"], smoke},
    }
    lb_sg = json.dumps(app_stack.resolve(app_stack.edge.load_balancer.connections.security_groups[0].security_group_id))
    for lid, res in template.find_resources("AWS::EC2::SecurityGroup").items():
        if json.dumps({"Fn::GetAtt": [lid, "GroupId"]}) == lb_sg:
            continue  # the internet-facing load balancer (test_edge.test_only_alb_public)
        assert not res["Properties"].get("SecurityGroupIngress"), lid  # no CIDR ingress on any task


# --------------------------------------------------------------------------- revisions, logs, outputs


def _app_template(**overrides) -> Template:
    app = make_app(**overrides)
    return Template.from_stack(build_stacks(app, DbOpsContext.from_app(app))["app"])


def test_service_keeps_task_definition_on_update():
    """Ruling R6: each service is pinned to the revision ARN it runs now, so a deploy with a new imageTag (or any
    CloudFormation update or rollback of the service) re-sends that revision; the new one is only registered."""
    before, after = _app_template(imageTag="aaa111"), _app_template(imageTag="bbb222")
    for name in SERVICES:
        lid, svc = _services(before)[name]
        assert svc["Properties"]["TaskDefinition"] == PINNED_ARNS[name], name  # verbatim, not a Ref
        assert svc["Properties"]["DesiredCount"] == SIZES[name][0], name
        assert _services(after)[name] == (lid, svc), name  # nothing in the service changes with the image
        assert json.dumps(_container(before, name)["Image"]) != json.dumps(_container(after, name)["Image"])
    # replaced revisions stay ACTIVE, so a pinned service, its updates and a rollback can still use them
    for lid, res in before.find_resources("AWS::ECS::TaskDefinition").items():
        assert res["UpdateReplacePolicy"] == "Retain" and res["DeletionPolicy"] == "Retain", lid


def test_bootstrap_creates_services_with_zero_tasks_on_the_new_revision():
    t = _app_template(serviceTaskDefinitionArns=None, bootstrap=True)
    td_ids = {r["Properties"]["Family"]: lid for lid, r in t.find_resources("AWS::ECS::TaskDefinition").items()}
    for name in SERVICES:
        props = _services(t)[name][1]["Properties"]
        assert props["DesiredCount"] == 0, name
        assert props["TaskDefinition"] == {"Ref": td_ids[f"dbops-{name}"]}, name
    # the real counts are outputs for DeployServices
    outputs = t.to_json()["Outputs"]
    for name in SERVICES:
        key = name.title().replace("-", "") + "DesiredCount"
        assert outputs[key]["Value"] == str(SIZES[name][0]), name


def test_pinned_services_keep_their_current_desired_counts():
    """Fix C1: a bootstrap run that failed before DeployServices leaves services at 0 tasks; the next run pins them
    with their current counts, so DeployInfra starts nothing and only DeployServices (from the outputs) scales."""
    counts = {"frontend": 0, "agent-api": 0, "executor": 0, "health-analytics": 3}
    t = _app_template(serviceDesiredCounts=json.dumps(counts))
    outputs = t.to_json()["Outputs"]
    for name in SERVICES:
        props = _services(t)[name][1]["Properties"]
        assert props["TaskDefinition"] == PINNED_ARNS[name], name
        assert props["DesiredCount"] == counts[name], name
        # DeployServices still deploys the spec counts
        assert outputs[name.title().replace("-", "") + "DesiredCount"]["Value"] == str(SIZES[name][0]), name


@pytest.mark.parametrize(
    ("counts", "message"),
    [
        ({"frontend": 2, "agent-api": 1, "executor": 1}, "missing health-analytics"),
        ({"frontend": 2, "agent-api": 1, "executor": 1, "health-analytics": -1}, "not an integer >= 0"),
        ({"frontend": "2", "agent-api": 1, "executor": 1, "health-analytics": 1}, "not an integer >= 0"),
        ({"frontend": True, "agent-api": 1, "executor": 1, "health-analytics": 1}, "not an integer >= 0"),
        ({"frontend": 2, "agent-api": 1, "executor": 1, "health-analytics": 1, "mock": 1}, "unknown mock"),
        ("[1]", "expected a service -> desired count mapping"),
    ],
)
def test_bad_desired_counts_fail(counts, message):
    value = counts if isinstance(counts, str) else json.dumps(counts)
    with pytest.raises(ValueError, match=message):
        DbOpsContext.from_app(make_app(serviceDesiredCounts=value))


def test_desired_counts_need_pins():
    with pytest.raises(ValueError, match="serviceDesiredCounts.*serviceTaskDefinitionArns"):
        DbOpsContext.from_app(make_app(serviceTaskDefinitionArns=None, bootstrap=True,
                                       serviceDesiredCounts=dict.fromkeys(SERVICES, 1)))


def test_pins_win_over_bootstrap():
    t = _app_template(bootstrap=True)
    for name in SERVICES:
        props = _services(t)[name][1]["Properties"]
        assert props["TaskDefinition"] == PINNED_ARNS[name] and props["DesiredCount"] == SIZES[name][0], name


def test_synth_fails_without_pins_or_bootstrap(capsys):
    app = make_app(serviceTaskDefinitionArns=None)
    with pytest.raises(ValueError, match="serviceTaskDefinitionArns.*bootstrap=true"):
        build_stacks(app, DbOpsContext.from_app(app))
    with pytest.raises(SystemExit):
        main(["--skip-network-checks"], app=make_app(serviceTaskDefinitionArns=None, bootstrap="false"))
    assert "bootstrap=true" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("pins", "message"),
    [
        ({k: v for k, v in PINNED_ARNS.items() if k != "executor"}, "missing executor"),
        ({**PINNED_ARNS, "mock": PINNED_ARNS["frontend"]}, "unknown mock"),
        ({**PINNED_ARNS, "executor": PINNED_ARNS["frontend"]}, "family dbops-executor"),
        ({**PINNED_ARNS, "executor": "dbops-executor:3"}, "not a task-definition revision ARN"),
        ({**PINNED_ARNS, "executor": PINNED_ARNS["executor"].replace(ACCOUNT, "222222222222")}, "not in"),
        ("not json", "not a JSON object"),
    ],
)
def test_bad_pin_maps_fail(pins, message):
    with pytest.raises(ValueError, match=message):
        DbOpsContext.from_app(make_app(serviceTaskDefinitionArns=pins))


def test_pins_accept_a_json_string_from_the_command_line():
    ctx = DbOpsContext.from_app(make_app(serviceTaskDefinitionArns=json.dumps(PINNED_ARNS), bootstrap="true"))
    assert ctx.service_task_definition_arns == PINNED_ARNS and ctx.bootstrap is True


def test_log_groups_30_days(template):
    groups = template.find_resources("AWS::Logs::LogGroup")
    assert len(groups) == len(SERVICES) + 2  # plus migrate and smoke
    for lid, res in groups.items():
        assert res["Properties"]["RetentionInDays"] == 30, lid
    for family, td in _task_defs(template).items():
        (c,) = td["ContainerDefinitions"]
        assert c["LogConfiguration"]["LogDriver"] == "awslogs", family
        assert c["LogConfiguration"]["Options"]["awslogs-group"]["Ref"] in groups, family


def test_outputs_for_the_pipeline(template):
    outputs = template.to_json()["Outputs"]
    td_ids = {r["Properties"]["Family"]: lid for lid, r in template.find_resources("AWS::ECS::TaskDefinition").items()}
    for name in SERVICES:
        key = name.title().replace("-", "")
        # the revision this run registered (not the pinned one), and the count to deploy it at
        assert outputs[f"{key}TaskDefinitionArn"]["Value"] == {"Ref": td_ids[f"dbops-{name}"]}, name
        assert outputs[f"{key}DesiredCount"]["Value"] == str(SIZES[name][0]), name
        assert outputs[f"{key}ServiceName"]["Value"], name
    assert outputs["MigrateTaskDefinitionArn"]["Value"] == {"Ref": td_ids["dbops-migrate"]}
    assert outputs["ClusterName"]["Value"] and outputs["MigrateSecurityGroupId"]["Value"]
    assert outputs["SmokeTaskDefinitionArn"]["Value"] == {"Ref": td_ids["dbops-smoke"]}
    assert outputs["SmokeSecurityGroupId"]["Value"] and outputs["AppSubnetIds"]["Value"]


def test_smoke_task_definition(template):
    """The pipeline's smoke probe: the agent-api image at this run's tag, no secrets, no AWS permissions."""
    td = _task_def(template, "smoke")
    (c,) = td["ContainerDefinitions"]
    assert c["Name"] == "smoke" and not c.get("Secrets") and not c.get("Environment")
    assert c["Command"][:2] == ["python", "-c"] and "SMOKE_URLS" in c["Command"][2]
    assert c["Image"] == _container(template, "migrate")["Image"]  # the agent-api image at this run's tag
    role_lid = td["TaskRoleArn"]["Fn::GetAtt"][0]
    role = template.find_resources("AWS::IAM::Role")[role_lid]["Properties"]
    assert not role.get("Policies") and not role.get("ManagedPolicyArns")
    attached = [p for p in template.find_resources("AWS::IAM::Policy").values()
                if {"Ref": role_lid} in p["Properties"]["Roles"]]
    assert not attached


def test_smoke_probe_exits_non_zero_on_any_failed_url(tmp_path):
    import subprocess
    import sys
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from dbops_infra.services import SMOKE_PROBE

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/healthz" else 503)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        def probe(urls: str) -> int:
            return subprocess.run([sys.executable, "-c", SMOKE_PROBE], env={"SMOKE_URLS": urls},
                                  capture_output=True, timeout=30, check=False).returncode
        assert probe(f"a={base}/healthz b={base}/healthz") == 0
        assert probe(f"a={base}/healthz b={base}/down") == 1
    finally:
        server.shutdown()


def test_main_synthesizes_all_stacks():
    assembly = main(["--skip-network-checks"], app=make_app())
    assert {s.stack_name for s in assembly.stacks} == {"DbOpsEcr", "DbOpsData", "DbOpsAuth", "DbOpsApp",
                                                       "DbOpsPipeline"}


def test_service_roles_have_fixed_names(template):
    """The pipeline's DeployServices may pass exactly these roles (pipeline_stack.TASK_ROLES), so they are named."""
    for service in ("frontend", "agent-api", "executor", "health-analytics"):
        td = _task_def(template, service)
        roles = template.find_resources("AWS::IAM::Role")
        task_role = roles[td["TaskRoleArn"]["Fn::GetAtt"][0]]["Properties"]
        exec_role = roles[td["ExecutionRoleArn"]["Fn::GetAtt"][0]]["Properties"]
        assert task_role["RoleName"] == f"dbops-{service}-task"
        assert exec_role["RoleName"] == f"dbops-{service}-exec"


def test_agent_api_task_role_reads_only_the_llm_secret(template):
    statements = _policies_on_role(template, _role_logical_id(template, "agent-api"))
    reads = [st for st in statements if "secretsmanager:GetSecretValue" in _as_list(st["Action"])]
    assert len(reads) == 1 and _as_list(reads[0]["Action"]) == ["secretsmanager:GetSecretValue"]
    assert reads[0]["Resource"] == f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:{LLM_SECRET}-??????"
    for service in BACKENDS:
        if service != "agent-api":
            text = json.dumps(_policies_on_role(template, _role_logical_id(template, service)))
            assert "secretsmanager" not in text, service


def test_llm_model_context_now_points_at_the_secret():
    app = make_app(llmModel="anthropic/claude-sonnet-5-5")
    with pytest.raises(ValueError, match=f"llmModel.*{LLM_SECRET}"):
        build_stacks(app, DbOpsContext.from_app(app))

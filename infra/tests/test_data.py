"""ECR and RDS stacks: CDK assertion tests with a fake context and a pre-populated VPC lookup."""

from __future__ import annotations

import json
from pathlib import Path

import aws_cdk as cdk
import pytest
from aws_cdk import aws_ec2 as ec2
from aws_cdk.assertions import Match, Template
from dbops_infra.context import DbOpsContext
from dbops_infra.data_stack import DbOpsData
from dbops_infra.ecr_stack import DbOpsEcr
from dbops_infra.main import main
from infra_fakes import make_app

MANAGED_TAG = "dbops:managed"


def _data(app: cdk.App | None = None) -> tuple[cdk.App, DbOpsData]:
    app = app or make_app()
    return app, DbOpsData(app, "DbOpsData", ctx=DbOpsContext.from_app(app))


# --------------------------------------------------------------------------- ECR


def test_ecr_repos_immutable_scan_keep_20():
    app = make_app()
    ecr = DbOpsEcr(app, "DbOpsEcr", env=DbOpsContext.from_app(app).env)
    assert set(ecr.repos) == {"frontend", "agent-api", "executor", "health-analytics"}
    t = Template.from_stack(ecr)
    repos = t.find_resources("AWS::ECR::Repository")
    assert len(repos) == 4
    names = set()
    for res in repos.values():
        props = res["Properties"]
        names.add(props["RepositoryName"])
        assert props["ImageTagMutability"] == "IMMUTABLE"
        assert props["ImageScanningConfiguration"] == {"ScanOnPush": True}
        rules = json.loads(props["LifecyclePolicy"]["LifecyclePolicyText"])["rules"]
        assert len(rules) == 1
        assert rules[0]["selection"]["countType"] == "imageCountMoreThan"
        assert rules[0]["selection"]["countNumber"] == 20
        assert rules[0]["selection"]["tagStatus"] == "any"
        assert rules[0]["action"] == {"type": "expire"}
        assert res["DeletionPolicy"] == "Retain"
    assert names == {"dbops/frontend", "dbops/agent-api", "dbops/executor", "dbops/health-analytics"}


# --------------------------------------------------------------------------- RDS


def test_rds_spec():
    _, data = _data()
    t = Template.from_stack(data)
    t.resource_count_is("AWS::RDS::DBInstance", 1)
    (_logical_id, db), = t.find_resources("AWS::RDS::DBInstance").items()
    props = db["Properties"]
    assert props["Engine"] == "postgres"
    assert str(props["EngineVersion"]).split(".")[0] == "16"
    assert props["DBInstanceClass"] == "db.t4g.medium"
    assert props["MultiAZ"] is True
    assert props["StorageEncrypted"] is True
    assert props["BackupRetentionPeriod"] == 7
    assert props["DeletionProtection"] is True
    assert props["StorageType"] == "gp3"
    assert props["MaxAllocatedStorage"] > int(props["AllocatedStorage"])
    assert props.get("PubliclyAccessible") is not True
    assert db["DeletionPolicy"] == "Snapshot"
    assert db["UpdateReplacePolicy"] == "Snapshot"
    # credentials: a generated Secrets Manager secret for user "dbops", rotation off
    t.has_resource_properties(
        "AWS::SecretsManager::Secret",
        {"GenerateSecretString": Match.object_like({"SecretStringTemplate": '{"username":"dbops"}'})},
    )
    t.resource_count_is("AWS::SecretsManager::RotationSchedule", 0)
    # subnet group on the db subnets
    t.has_resource_properties("AWS::RDS::DBSubnetGroup", {"SubnetIds": ["subnet-0c010000", "subnet-0c020000"]})
    assert data.db_secret.secret_arn == data.db.secret.secret_arn


def _tags_of(resource: dict) -> list[str]:
    tags = resource.get("Properties", {}).get("Tags", [])
    if isinstance(tags, dict):
        return list(tags)
    return [t.get("Key") for t in tags if isinstance(t, dict)]


def test_rds_has_no_dbops_managed_tag():
    # Synthesize the whole app the way app.py does, so an App-level Tags.of(app).add(...) would be caught too.
    assembly = main(["--skip-network-checks"], app=make_app())
    for stack in assembly.stacks:
        template = stack.template
        for logical_id, res in template.get("Resources", {}).items():
            assert MANAGED_TAG not in _tags_of(res), f"{stack.stack_name}/{logical_id} carries {MANAGED_TAG}"
            # DbOpsApp names the tag legitimately: the services' DBOPS_SCOPE_TAG_KEY and the IAM conditions.
            if stack.stack_name != "DbOpsApp":
                assert MANAGED_TAG not in json.dumps(res), f"{stack.stack_name}/{logical_id} mentions {MANAGED_TAG}"
    assert MANAGED_TAG not in (Path(__file__).parents[1] / "app.py").read_text()


def _ingress_rules(template: Template, db_sg_logical_id: str) -> list[dict]:
    """Every ingress rule targeting the DB security group: inline ones and standalone resources."""
    sg = template.find_resources("AWS::EC2::SecurityGroup")[db_sg_logical_id]
    rules = list(sg["Properties"].get("SecurityGroupIngress", []))
    for res in template.find_resources("AWS::EC2::SecurityGroupIngress").values():
        group = json.dumps(res["Properties"]["GroupId"])
        if db_sg_logical_id in group:
            rules.append(res["Properties"])
    return rules


def test_db_sg_allows_5432_only_from_service_sgs():
    # Before any service is allowed in, the DB security group has no ingress at all.
    _, bare = _data()
    assert _ingress_rules(Template.from_stack(bare), bare.get_logical_id(bare.db_sg.node.default_child)) == []

    app, data = _data()
    db_sg_id = data.get_logical_id(data.db_sg.node.default_child)

    # Task 13's services live in another stack; allow_from must put the rule there (no dependency cycle).
    services = cdk.Stack(app, "DbOpsApp", env=data.ctx.env)
    svc_sg = ec2.SecurityGroup(services, "ServiceSg", vpc=data.network.vpc)
    data.allow_from(svc_sg)
    # A same-stack SG works as well.
    local_sg = ec2.SecurityGroup(data, "LocalSg", vpc=data.network.vpc)
    data.allow_from(local_sg)

    t_data = Template.from_stack(data)
    t_svc = Template.from_stack(services)

    local_rules = _ingress_rules(t_data, db_sg_id)
    assert len(local_rules) == 1
    assert local_rules[0]["FromPort"] == 5432 and local_rules[0]["ToPort"] == 5432
    assert local_rules[0]["IpProtocol"] == "tcp"
    assert "LocalSg" in json.dumps(local_rules[0]["SourceSecurityGroupId"])

    remote = list(t_svc.find_resources("AWS::EC2::SecurityGroupIngress").values())
    assert len(remote) == 1
    rule = remote[0]["Properties"]
    assert (rule["FromPort"], rule["ToPort"], rule["IpProtocol"]) == (5432, 5432, "tcp")
    assert "ServiceSg" in json.dumps(rule["SourceSecurityGroupId"])
    # a cross-stack reference to the DB security group in DbOpsData (an export or a stack-output reference)
    assert "DbSecurityGroup" in json.dumps(rule["GroupId"]) and "DbOpsData" in json.dumps(rule["GroupId"])

    for r in local_rules + [rule]:
        assert "CidrIp" not in r and "CidrIpv6" not in r

    # the data stack must not depend on the services stack
    assert services not in data.dependencies
    app.synth()  # no cycles


def test_db_sg_has_no_open_egress():
    _, data = _data()
    sg = Template.from_stack(data).find_resources("AWS::EC2::SecurityGroup")[
        data.get_logical_id(data.db_sg.node.default_child)
    ]
    for rule in sg["Properties"].get("SecurityGroupEgress", []):
        assert rule.get("CidrIp") != "0.0.0.0/0" or rule.get("IpProtocol") == "icmp"


def test_rds_master_secret_retained_with_the_snapshot():
    """RemovalPolicy.SNAPSHOT keeps a final snapshot; the generated master secret must outlive the stack too, or
    the snapshot's credentials are lost (final review item 4)."""
    _, data = _data()
    secrets = Template.from_stack(data).find_resources(
        "AWS::SecretsManager::Secret",
        {"Properties": {"GenerateSecretString": Match.object_like({"SecretStringTemplate": '{"username":"dbops"}'})}},
    )
    ((_lid, secret),) = secrets.items()
    assert secret["DeletionPolicy"] == "Retain"
    assert secret["UpdateReplacePolicy"] == "Retain"


def _rds_props(**overrides) -> dict:
    app = make_app(**overrides)
    data = DbOpsData(app, "DbOpsData", ctx=DbOpsContext.from_app(app))
    return next(iter(Template.from_stack(data).find_resources("AWS::RDS::DBInstance").values()))["Properties"]


def test_rds_backup_retention_from_context():
    # AWS free-plan accounts reject retention above their limit; dbBackupRetentionDays lowers it.
    assert _rds_props(dbBackupRetentionDays=1)["BackupRetentionPeriod"] == 1
    assert _rds_props(dbBackupRetentionDays="3")["BackupRetentionPeriod"] == 3  # `-c key=value` is a string


@pytest.mark.parametrize("bad", [0, 36, "seven", 1.5, True])
def test_rds_backup_retention_rejects_bad_values(bad):
    with pytest.raises(ValueError, match="dbBackupRetentionDays"):
        DbOpsContext.from_app(make_app(dbBackupRetentionDays=bad))


def test_free_plan_database_uses_free_tier_settings():
    props = _rds_props(freePlan=True, dbBackupRetentionDays=None)
    assert props["DBInstanceClass"] == "db.t4g.micro"
    assert props["MultiAZ"] is False
    assert props["AllocatedStorage"] == "20"
    assert "MaxAllocatedStorage" not in props  # no storage autoscaling past the free 20 GB
    assert props["BackupRetentionPeriod"] == 1
    # an explicit retention still wins (within the account's limit)
    assert _rds_props(freePlan="true", dbBackupRetentionDays=2)["BackupRetentionPeriod"] == 2


def test_paid_plan_database_unchanged_by_default():
    props = _rds_props(dbBackupRetentionDays=None)
    assert props["DBInstanceClass"] == "db.t4g.medium"
    assert props["MultiAZ"] is True
    assert props["MaxAllocatedStorage"] == 100
    assert props["BackupRetentionPeriod"] == 7


def test_free_plan_flag_validated():
    with pytest.raises(ValueError, match="freePlan"):
        DbOpsContext.from_app(make_app(freePlan="yes"))

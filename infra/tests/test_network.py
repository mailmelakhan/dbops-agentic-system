"""Context parsing, existing-VPC import and the pre-synth network route checks. No test calls AWS."""

from __future__ import annotations

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template
from dbops_infra.checks import NetworkCheckError, check_network, run_network_checks
from dbops_infra.context import DbOpsContext
from dbops_infra.data_stack import DbOpsData
from dbops_infra.main import build_stacks, main
from dbops_infra.network import import_network
from infra_fakes import ACCOUNT, APP, DB, PUBLIC, REGION, VPC_ID, make_app, make_new_vpc_app

# --------------------------------------------------------------------------- context


def test_context_missing_key_named():
    with pytest.raises(ValueError, match="vpcId"):
        DbOpsContext.from_app(make_app(vpcId=None))
    with pytest.raises(ValueError, match="appSubnetIds"):
        DbOpsContext.from_app(make_app(appSubnetIds=None))


def test_context_bad_values_named():
    with pytest.raises(ValueError, match="createVpcEndpoints"):
        DbOpsContext.from_app(make_app(createVpcEndpoints="maybe"))
    with pytest.raises(ValueError, match="publicSubnetIds"):
        DbOpsContext.from_app(make_app(publicSubnetIds=["sg-123"]))
    with pytest.raises(ValueError, match="vpcId"):
        DbOpsContext.from_app(make_app(vpcId="vpc_nope"))
    with pytest.raises(ValueError, match="healthAlertsQueueUrls"):
        DbOpsContext.from_app(make_app(healthAlertsQueueUrls="eu-west-1"))


def test_context_defaults_and_cli_strings():
    # `cdk synth -c key=value` passes strings, so lists and booleans must also parse from strings.
    ctx = DbOpsContext.from_app(
        make_app(
            dbSubnetIds=None,
            publicSubnetIds=",".join(PUBLIC),
            appSubnetIds=" subnet-0b010000 , subnet-0b020000 ",
            wafRateBlock="true",
            healthAlertsQueueUrls="eu-west-1=https://sqs.eu-west-1.amazonaws.com/111111111111/q",
        )
    )
    assert ctx.public_subnet_ids == tuple(PUBLIC)
    assert ctx.app_subnet_ids == tuple(APP)
    assert ctx.db_subnet_ids == tuple(APP)  # defaults to appSubnetIds
    assert ctx.create_vpc_endpoints is False
    assert ctx.waf_rate_block is True
    assert ctx.dbops_aws_regions == (REGION,)  # defaults to the home region
    assert ctx.health_alerts_queue_urls == {"eu-west-1": "https://sqs.eu-west-1.amazonaws.com/111111111111/q"}
    assert ctx.certificate_arn is None and ctx.domain_name is None and ctx.hosted_zone_id is None
    assert ctx.env.account == ACCOUNT and ctx.env.region == REGION


def test_context_account_region_from_cdk_default_env(monkeypatch):
    monkeypatch.setenv("CDK_DEFAULT_ACCOUNT", "222222222222")
    monkeypatch.setenv("CDK_DEFAULT_REGION", "us-east-1")
    ctx = DbOpsContext.from_app(make_app(account=None, region=None, serviceTaskDefinitionArns=None))
    # the account follows the credentials; the region defaults to us-east-2, not to the CLI profile's region
    assert (ctx.account, ctx.region) == ("222222222222", "us-east-2")
    assert ctx.dbops_aws_regions == ("us-east-2",)
    ctx = DbOpsContext.from_app(make_app(account=None, region="eu-west-1", serviceTaskDefinitionArns=None))
    assert ctx.region == "eu-west-1"  # an explicit region still wins
    monkeypatch.delenv("CDK_DEFAULT_ACCOUNT")
    with pytest.raises(ValueError, match="account"):
        DbOpsContext.from_app(make_app(account=None))


# --------------------------------------------------------------------------- import_network


def _stack(app: cdk.App, ctx: DbOpsContext) -> cdk.Stack:
    return cdk.Stack(app, "Probe", env=ctx.env)


def test_import_network_uses_lookup_and_subnet_ids():
    app = make_app()
    ctx = DbOpsContext.from_app(app)
    net = import_network(_stack(app, ctx), ctx)
    assert net.vpc.vpc_id == VPC_ID
    assert [s.subnet_id for s in net.public_subnets] == PUBLIC
    assert [s.subnet_id for s in net.app_subnets] == APP
    assert [s.subnet_id for s in net.db_subnets] == DB
    assert {s.availability_zone for s in net.app_subnets} == {"eu-west-1a", "eu-west-1b"}


def test_import_network_rejects_subnet_outside_vpc():
    app = make_app(appSubnetIds=["subnet-0b010000", "subnet-0fff0000"])
    ctx = DbOpsContext.from_app(app)
    with pytest.raises(ValueError, match=r"appSubnetIds.*subnet-0fff.*vpc-0abc1234"):
        import_network(_stack(app, ctx), ctx)


def test_import_network_rejects_single_az():
    app = make_app(publicSubnetIds=["subnet-0a010000"])
    ctx = DbOpsContext.from_app(app)
    with pytest.raises(ValueError, match=r"publicSubnetIds.*2 availability zones"):
        import_network(_stack(app, ctx), ctx)


def test_import_network_tolerates_cdk_dummy_lookup_pass():
    # Before the CLI resolves the lookup, CDK hands back a dummy VPC; synth must not fail on that pass.
    app = cdk.App(
        context={"account": ACCOUNT, "region": REGION, "vpcId": "vpc-0def5678",
                 "publicSubnetIds": PUBLIC, "appSubnetIds": APP}
    )
    ctx = DbOpsContext.from_app(app)
    net = import_network(_stack(app, ctx), ctx)
    assert len(net.app_subnets) == 2


# --------------------------------------------------------------------------- VPC endpoints


def test_no_vpc_endpoints_by_default():
    app = make_app()
    data = DbOpsData(app, "DbOpsData", ctx=DbOpsContext.from_app(app))
    Template.from_stack(data).resource_count_is("AWS::EC2::VPCEndpoint", 0)


def test_vpc_endpoints_when_enabled():
    app = make_app(createVpcEndpoints=True)
    data = DbOpsData(app, "DbOpsData", ctx=DbOpsContext.from_app(app))
    t = Template.from_stack(data)
    endpoints = t.find_resources("AWS::EC2::VPCEndpoint")
    assert len(endpoints) == 4
    services = set()
    for res in endpoints.values():
        props = res["Properties"]
        assert props["VpcEndpointType"] == "Interface"
        assert props["PrivateDnsEnabled"] is True
        assert props["VpcId"] == VPC_ID
        assert sorted(props["SubnetIds"]) == sorted(APP)
        services.add(str(props["ServiceName"]))
    # interface endpoints only: a gateway endpoint edits route tables, which DB Ops must never touch
    assert services == {f"com.amazonaws.{REGION}.{name}" for name in ("ecr.api", "ecr.dkr", "logs", "secretsmanager")}
    t.has_resource_properties("AWS::EC2::SecurityGroup", Match.object_like({"VpcId": VPC_ID}))


# --------------------------------------------------------------------------- route checks


class StubEc2:
    """Stands in for a boto3 EC2 client: only the two read calls the checks make."""

    def __init__(self, subnets: list[dict], route_tables: list[dict]):
        self.subnets = subnets
        self.route_tables = route_tables
        self.calls: list[tuple[str, dict]] = []

    def describe_subnets(self, **kwargs):
        self.calls.append(("describe_subnets", kwargs))
        return {"Subnets": self.subnets}

    def describe_route_tables(self, **kwargs):
        self.calls.append(("describe_route_tables", kwargs))
        return {"RouteTables": self.route_tables}


def _subnet(sid: str, az: str) -> dict:
    return {"SubnetId": sid, "VpcId": VPC_ID, "AvailabilityZone": az}


def _rt(rid: str, subnets: list[str], routes: list[dict], main: bool = False) -> dict:
    assocs = [{"SubnetId": s, "Main": False} for s in subnets]
    if main:
        assocs.append({"Main": True})
    return {"RouteTableId": rid, "VpcId": VPC_ID, "Associations": assocs, "Routes": routes}


LOCAL = {"DestinationCidrBlock": "10.0.0.0/16", "GatewayId": "local", "State": "active"}
IGW = {"DestinationCidrBlock": "0.0.0.0/0", "GatewayId": "igw-0123", "State": "active"}
NAT = {"DestinationCidrBlock": "0.0.0.0/0", "NatGatewayId": "nat-0123", "State": "active"}


def _healthy_stub() -> StubEc2:
    return StubEc2(
        subnets=[
            _subnet("subnet-0a010000", "eu-west-1a"), _subnet("subnet-0a020000", "eu-west-1b"),
            _subnet("subnet-0b010000", "eu-west-1a"), _subnet("subnet-0b020000", "eu-west-1b"),
            _subnet("subnet-0c010000", "eu-west-1a"), _subnet("subnet-0c020000", "eu-west-1b"),
        ],
        route_tables=[
            _rt("rtb-public", ["subnet-0a010000", "subnet-0a020000"], [LOCAL, IGW]),
            # subnet-0b010000 has no explicit association: it uses the main route table (NAT)
            _rt("rtb-main", [], [LOCAL, NAT], main=True),
            _rt("rtb-app-b", ["subnet-0b020000"], [LOCAL, NAT]),
            _rt("rtb-db", ["subnet-0c010000", "subnet-0c020000"], [LOCAL]),
        ],
    )


def _ctx(**overrides) -> DbOpsContext:
    return DbOpsContext.from_app(make_app(**overrides))


def test_network_checks_pass_on_healthy_network():
    stub = _healthy_stub()
    assert check_network(stub, _ctx()) == []
    for name, kwargs in stub.calls:
        assert {"Name": "vpc-id", "Values": [VPC_ID]} in kwargs["Filters"], name


def test_network_checks():
    stub = StubEc2(
        subnets=[
            _subnet("subnet-0a010000", "eu-west-1a"), _subnet("subnet-0a020000", "eu-west-1b"),
            _subnet("subnet-0b010000", "eu-west-1a"), _subnet("subnet-0b020000", "eu-west-1b"),
            _subnet("subnet-0c010000", "eu-west-1a"), _subnet("subnet-0c020000", "eu-west-1a"),  # one AZ only
        ],
        route_tables=[
            _rt("rtb-public-a", ["subnet-0a010000"], [LOCAL, IGW]),
            _rt("rtb-public-b", ["subnet-0a020000"], [LOCAL]),  # missing IGW route
            _rt("rtb-app-a", ["subnet-0b010000"], [LOCAL, NAT]),
            _rt("rtb-app-b", ["subnet-0b020000"], [LOCAL, IGW]),  # missing NAT route
            _rt("rtb-main", [], [LOCAL], main=True),
        ],
    )
    problems = check_network(stub, _ctx())
    assert len(problems) == 3, problems
    text = "\n".join(problems)
    assert "publicSubnetIds: subnet subnet-0a020000 (route table rtb-public-b) has no 0.0.0.0/0 route to an internet gateway" in text
    assert "appSubnetIds: subnet subnet-0b020000 (route table rtb-app-b) has no 0.0.0.0/0 route to a NAT gateway" in text
    assert "dbSubnetIds: subnets span 1 availability zone (eu-west-1a); at least 2 are required" in text


def test_network_checks_subnet_not_in_vpc():
    stub = _healthy_stub()
    problems = check_network(stub, _ctx(appSubnetIds=["subnet-0b010000", "subnet-0fff0000"], dbSubnetIds=None))
    assert any("appSubnetIds: subnet subnet-0fff0000 is not in VPC vpc-0abc1234" in p for p in problems), problems


def test_run_network_checks_raises_with_every_problem():
    stub = _healthy_stub()
    stub.route_tables = [_rt("rtb-main", [], [LOCAL], main=True)]
    with pytest.raises(NetworkCheckError) as err:
        run_network_checks(_ctx(), ec2_client=stub)
    msg = str(err.value)
    assert msg.count("internet gateway") == 2 and msg.count("NAT gateway") == 2


# --------------------------------------------------------------------------- app entry point


def test_main_runs_checks_before_synth_and_fails_clearly(capsys):
    stub = _healthy_stub()
    stub.route_tables = [_rt("rtb-main", [], [LOCAL], main=True)]
    with pytest.raises(SystemExit) as exit_:
        main([], app=make_app(), ec2_client=stub)
    assert exit_.value.code == 1
    assert "internet gateway" in capsys.readouterr().err


def test_main_skips_checks_by_flag_or_context():
    class Boom:
        def __getattr__(self, name):
            raise AssertionError("network checks must be skipped")

    assert main(["--skip-network-checks"], app=make_app(), ec2_client=Boom()) is not None
    assert main([], app=make_app(skipNetworkChecks="true"), ec2_client=Boom()) is not None


def test_main_synthesizes_ecr_and_data_stacks():  # plus Task 13's stacks
    assembly = main([], app=make_app(), ec2_client=_healthy_stub())
    names = {s.stack_name for s in assembly.stacks}
    assert {"DbOpsEcr", "DbOpsData"} <= names


# --------------------------------------------------------------------------- createVpc: DB Ops builds its own VPC


def _new_vpc_stacks(**overrides) -> dict[str, cdk.Stack]:
    app = make_new_vpc_app(**overrides)
    return build_stacks(app, DbOpsContext.from_app(app))


def test_context_create_vpc_needs_no_vpc_or_subnet_keys():
    ctx = DbOpsContext.from_app(make_new_vpc_app())
    assert ctx.create_vpc is True
    assert ctx.vpc_id is None
    assert ctx.public_subnet_ids == ctx.app_subnet_ids == ctx.db_subnet_ids == ()
    assert ctx.vpc_cidr == "10.10.0.0/16"


def test_context_create_vpc_rejects_existing_vpc_keys():
    for key, value in (("vpcId", VPC_ID), ("publicSubnetIds", PUBLIC), ("appSubnetIds", APP), ("dbSubnetIds", DB)):
        with pytest.raises(ValueError, match=f"{key}: not used with createVpc=true"):
            DbOpsContext.from_app(make_new_vpc_app(**{key: value}))


def test_context_vpc_cidr_validated():
    assert DbOpsContext.from_app(make_new_vpc_app(vpcCidr="10.50.0.0/16")).vpc_cidr == "10.50.0.0/16"
    for bad in ("10.50.0.0", "10.50.0.0/28", "300.1.0.0/16", "8.8.0.0/16"):
        with pytest.raises(ValueError, match="vpcCidr"):
            DbOpsContext.from_app(make_new_vpc_app(vpcCidr=bad))
    with pytest.raises(ValueError, match="vpcCidr: only used with createVpc=true"):
        DbOpsContext.from_app(make_app(vpcCidr="10.50.0.0/16"))


def test_create_vpc_builds_two_az_vpc_with_one_nat_in_the_data_stack():
    stacks = _new_vpc_stacks()
    data = Template.from_stack(stacks["data"])
    data.resource_count_is("AWS::EC2::VPC", 1)
    data.has_resource_properties("AWS::EC2::VPC", {"CidrBlock": "10.10.0.0/16", "EnableDnsHostnames": True,
                                                    "EnableDnsSupport": True})
    data.resource_count_is("AWS::EC2::Subnet", 6)  # public, app and db in each of 2 AZs
    data.resource_count_is("AWS::EC2::NatGateway", 1)
    data.resource_count_is("AWS::EC2::InternetGateway", 1)
    azs = {r["Properties"]["AvailabilityZone"] for r in data.find_resources("AWS::EC2::Subnet").values()}
    assert azs == {"eu-west-1a", "eu-west-1b"}
    # the free S3 gateway endpoint (ECR image layers skip the NAT); no paid interface endpoints by default
    data.has_resource_properties("AWS::EC2::VPCEndpoint", {"VpcEndpointType": "Gateway"})
    data.resource_count_is("AWS::EC2::VPCEndpoint", 1)
    # nothing network-shaped in the app stack: it uses the data stack's VPC
    app = Template.from_stack(stacks["app"])
    app.resource_count_is("AWS::EC2::VPC", 0)
    app.resource_count_is("AWS::EC2::Subnet", 0)


def test_create_vpc_subnet_roles():
    data_stack = _new_vpc_stacks()["data"]
    net = data_stack.network
    assert len(net.public_subnets) == len(net.app_subnets) == len(net.db_subnets) == 2
    t = Template.from_stack(data_stack)
    subnets = t.find_resources("AWS::EC2::Subnet")

    def logical_ids(group: list) -> set[str]:
        return {data_stack.get_logical_id(s.node.default_child) for s in group}

    assert all(subnets[i]["Properties"]["MapPublicIpOnLaunch"] for i in logical_ids(net.public_subnets))
    assert not any(subnets[i]["Properties"]["MapPublicIpOnLaunch"] for i in logical_ids(net.app_subnets))
    # the database subnets are isolated: no default route at all
    routes = t.find_resources("AWS::EC2::Route")
    routed_tables = {str(r["Properties"]["RouteTableId"]) for r in routes.values()}
    for s in net.db_subnets:
        assert str(data_stack.resolve(s.route_table.route_table_id)) not in routed_tables
    # the app subnets' default route goes to the NAT gateway
    app_tables = {str(data_stack.resolve(s.route_table.route_table_id)) for s in net.app_subnets}
    nat_routes = [r for r in routes.values() if "NatGatewayId" in r["Properties"]]
    assert {str(r["Properties"]["RouteTableId"]) for r in nat_routes} == app_tables
    # the database's subnet group is the db subnets
    group = next(iter(t.find_resources("AWS::RDS::DBSubnetGroup").values()))
    assert sorted(map(str, group["Properties"]["SubnetIds"])) == sorted(
        str(data_stack.resolve(s.subnet_id)) for s in net.db_subnets
    )


def test_create_vpc_with_interface_endpoints_too():
    data = Template.from_stack(_new_vpc_stacks(createVpcEndpoints=True)["data"])
    data.resource_count_is("AWS::EC2::VPCEndpoint", 5)  # 4 interface endpoints + the S3 gateway endpoint


def test_create_vpc_skips_the_network_checks():
    class Boom:
        def __getattr__(self, name):
            raise AssertionError("network checks must not call EC2 when DB Ops creates the VPC")

    assembly = main([], app=make_new_vpc_app(), ec2_client=Boom())
    assert {s.stack_name for s in assembly.stacks} >= {"DbOpsData", "DbOpsApp"}

"""The network DB Ops runs in: an existing VPC imported by ID (spec §5.0), or, with ``createVpc=true``, a VPC
DB Ops creates itself (``create_network``, in DbOpsData). Nothing in an imported network is created or changed, except
the optional interface endpoints behind ``createVpcEndpoints``.

Subnets are taken from the ``Vpc.from_lookup`` result by ID rather than built with ``Subnet.from_subnet_id``: the
looked-up subnets carry their availability zone and route table, which the 2-AZ validation, the RDS subnet group
and the load balancer (Task 14) all need; a bare ``from_subnet_id`` subnet throws when its AZ is read.
"""

from __future__ import annotations

from dataclasses import dataclass

from aws_cdk import aws_ec2 as ec2
from constructs import Construct

from .context import DbOpsContext

# CDK's placeholder VPC ID on the first synth pass, before the CLI has resolved the lookup into cdk.context.json.
_DUMMY_LOOKUP_VPC_ID = "vpc-12345"

MIN_AZS = 2

ENDPOINT_SERVICES = {
    "EcrApi": ec2.InterfaceVpcEndpointAwsService.ECR,
    "EcrDocker": ec2.InterfaceVpcEndpointAwsService.ECR_DOCKER,
    "Logs": ec2.InterfaceVpcEndpointAwsService.CLOUDWATCH_LOGS,
    "SecretsManager": ec2.InterfaceVpcEndpointAwsService.SECRETS_MANAGER,
}


@dataclass(frozen=True)
class Network:
    vpc: ec2.IVpc
    public_subnets: list[ec2.ISubnet]
    app_subnets: list[ec2.ISubnet]
    db_subnets: list[ec2.ISubnet]


def import_network(scope: Construct, ctx: DbOpsContext) -> Network:
    """Look the VPC up by ``vpcId`` and pick the configured subnets out of it.

    Raises ``ValueError`` if a subnet isn't in the VPC or a list spans fewer than 2 AZs.
    """
    vpc = ec2.Vpc.from_lookup(scope, "Vpc", vpc_id=ctx.vpc_id)

    if vpc.vpc_id != ctx.vpc_id:
        # Dummy pass: the CLI will resolve the lookup and synthesize again. Return the placeholder subnets so the
        # rest of the app can build; never validate against placeholder data.
        if vpc.vpc_id != _DUMMY_LOOKUP_VPC_ID:
            raise ValueError(f"vpcId: lookup returned {vpc.vpc_id}, expected {ctx.vpc_id}")
        return Network(vpc, list(vpc.public_subnets), list(vpc.private_subnets), list(vpc.private_subnets))

    by_id = {s.subnet_id: s for s in [*vpc.public_subnets, *vpc.private_subnets, *vpc.isolated_subnets]}

    def pick(key: str, ids: tuple[str, ...]) -> list[ec2.ISubnet]:
        missing = [sid for sid in ids if sid not in by_id]
        if missing:
            raise ValueError(f"{key}: subnet(s) {', '.join(missing)} are not in VPC {ctx.vpc_id}")
        subnets = [by_id[sid] for sid in ids]
        azs = sorted({s.availability_zone for s in subnets})
        if len(azs) < MIN_AZS:
            raise ValueError(
                f"{key}: subnets span {len(azs)} availability zone(s) ({', '.join(azs)}); "
                f"at least {MIN_AZS} availability zones are required"
            )
        return subnets

    return Network(
        vpc=vpc,
        public_subnets=pick("publicSubnetIds", ctx.public_subnet_ids),
        app_subnets=pick("appSubnetIds", ctx.app_subnet_ids),
        db_subnets=pick("dbSubnetIds", ctx.db_subnet_ids),
    )


# Subnet groups of a created VPC, one subnet per AZ each: the ALB (public), the Fargate tasks (private, out through
# the NAT gateway) and the database (isolated: no route out at all).
PUBLIC_GROUP, APP_GROUP, DB_GROUP = "Public", "App", "Db"
NAT_GATEWAYS = 1  # one NAT for cost; an AZ outage then also cuts the other AZ's outbound traffic


def create_network(scope: Construct, ctx: DbOpsContext) -> Network:
    """Create a 2-AZ VPC (``vpcCidr``) with public, app and database subnets, one NAT gateway and a free S3 gateway
    endpoint (ECR image layers come from S3, so pulls skip the NAT's data charge).

    The AZs come from CDK's availability-zones lookup, cached in cdk.context.json like the VPC lookup: the pipeline's
    synth cannot look them up itself.
    """
    vpc = ec2.Vpc(
        scope,
        "Vpc",
        ip_addresses=ec2.IpAddresses.cidr(ctx.vpc_cidr),
        max_azs=MIN_AZS,
        nat_gateways=NAT_GATEWAYS,
        subnet_configuration=[
            ec2.SubnetConfiguration(name=PUBLIC_GROUP, subnet_type=ec2.SubnetType.PUBLIC, cidr_mask=24),
            ec2.SubnetConfiguration(name=APP_GROUP, subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS, cidr_mask=22),
            ec2.SubnetConfiguration(name=DB_GROUP, subnet_type=ec2.SubnetType.PRIVATE_ISOLATED, cidr_mask=24),
        ],
        gateway_endpoints={
            "S3": ec2.GatewayVpcEndpointOptions(
                service=ec2.GatewayVpcEndpointAwsService.S3,
                subnets=[ec2.SubnetSelection(subnet_group_name=APP_GROUP)],
            )
        },
    )
    return Network(
        vpc=vpc,
        public_subnets=vpc.select_subnets(subnet_group_name=PUBLIC_GROUP).subnets,
        app_subnets=vpc.select_subnets(subnet_group_name=APP_GROUP).subnets,
        db_subnets=vpc.select_subnets(subnet_group_name=DB_GROUP).subnets,
    )


def add_vpc_endpoints(scope: Construct, network: Network) -> list[ec2.InterfaceVpcEndpoint]:
    """Interface endpoints (private DNS) for ECR, Logs and Secrets Manager in the app subnets.

    Only called when ``createVpcEndpoints=true``: an existing private-DNS endpoint for the same service would
    conflict. No S3 gateway endpoint here, because that edits route tables, which DB Ops never touches in an imported
    VPC; a VPC DB Ops creates gets one from ``create_network``.
    """
    return [
        ec2.InterfaceVpcEndpoint(
            scope,
            f"{name}Endpoint",
            vpc=network.vpc,
            service=service,
            subnets=ec2.SubnetSelection(subnets=network.app_subnets),
            private_dns_enabled=True,
            open=True,  # 443 from the VPC CIDR
        )
        for name, service in ENDPOINT_SERVICES.items()
    ]

"""DbOpsData: DB Ops' own PostgreSQL (spec §5.1).

This database must never carry the ``dbops:managed`` scope tag: DB Ops must not watch, alarm on or change itself.
"""

from __future__ import annotations

import aws_cdk as cdk
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_rds as rds
from aws_cdk import aws_secretsmanager as secretsmanager
from constructs import Construct

from .context import DbOpsContext
from .network import Network, add_vpc_endpoints, import_network

DB_PORT = 5432
DB_USER = "dbops"
DB_NAME = "dbops"
ALLOCATED_STORAGE_GIB = 20  # grows to 100 GiB by storage autoscaling


class DbOpsData(cdk.Stack):
    """Exposes ``db``, ``db_secret``, ``db_sg`` and ``network``; ``allow_from(sg)`` opens 5432 to a service SG."""

    def __init__(self, scope: Construct, construct_id: str = "DbOpsData", *, ctx: DbOpsContext, **kwargs) -> None:
        super().__init__(scope, construct_id, env=ctx.env, **kwargs)
        self.ctx = ctx
        self.network: Network = import_network(self, ctx)

        if ctx.create_vpc_endpoints:
            add_vpc_endpoints(self, self.network)

        # No ingress here: each service security group is added through allow_from (Task 13).
        self.db_sg = ec2.SecurityGroup(
            self,
            "DbSecurityGroup",
            vpc=self.network.vpc,
            description="DB Ops PostgreSQL: 5432 from the DB Ops service tasks only",
            allow_all_outbound=False,
        )

        self.db = rds.DatabaseInstance(
            self,
            "Database",
            engine=rds.DatabaseInstanceEngine.postgres(version=rds.PostgresEngineVersion.VER_16),
            instance_type=ec2.InstanceType("t4g.medium"),
            vpc=self.network.vpc,
            vpc_subnets=ec2.SubnetSelection(subnets=self.network.db_subnets),
            security_groups=[self.db_sg],
            port=DB_PORT,
            database_name=DB_NAME,
            credentials=rds.Credentials.from_generated_secret(DB_USER),  # rotation off (spec §5.2)
            multi_az=True,
            storage_encrypted=True,
            storage_type=rds.StorageType.GP3,
            allocated_storage=ALLOCATED_STORAGE_GIB,
            max_allocated_storage=100,
            backup_retention=cdk.Duration.days(7),
            deletion_protection=True,
            removal_policy=cdk.RemovalPolicy.SNAPSHOT,
            publicly_accessible=False,
        )
        # The final snapshot (RemovalPolicy.SNAPSHOT) is useless without its master credentials: keep the secret.
        # (``db.secret`` is the target attachment; the generated DatabaseSecret is the instance's "Secret" child.)
        self.db.node.find_child("Secret").apply_removal_policy(cdk.RemovalPolicy.RETAIN)
        self.db_secret: secretsmanager.ISecret = self.db.secret

    def allow_from(self, sg: ec2.ISecurityGroup) -> None:
        """Allow 5432 from a service security group.

        ``remote_rule=True`` puts the ingress rule in the peer's stack when it lives elsewhere (Task 13's app stack),
        so this stack never depends on the services stack and no cross-stack cycle forms.
        """
        self.db_sg.add_ingress_rule(
            sg,
            ec2.Port.tcp(DB_PORT),
            f"PostgreSQL from {sg.node.path}",
            remote_rule=True,
        )

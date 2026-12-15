"""DbOpsApp, services part (deployment design §5.1-§5.3): the ECS cluster with a Service Connect namespace, the four
Fargate services, the ``dbops-migrate`` task definition, task and execution roles, secrets and log groups; the load
balancer, sign-in, ``/logout`` and WAF in front of the frontend (edge.py, §5.4) and the ops alarms (alarms.py, §5.5).

Task-definition revisions (ruling R6): CloudFormation must never move a service to a new revision; the pipeline
does that after Migrate (deployment design §6, "Ordering"). Two modes, chosen by context:

- ``serviceTaskDefinitionArns`` (the normal case): each service's ``TaskDefinition`` is the pinned revision ARN it
  runs now, so a CloudFormation update of the service re-sends that same revision. New revisions are still
  registered (the task definitions are ordinary resources), and their ARNs are stack outputs. After DeployServices
  has rolled the services, the pipeline's RePin stage (ruling R7) deploys this stack again with the revisions now
  running; until it has, a CloudFormation rollback of this stack re-sends the *previous* run's pins, i.e. the
  revisions the services ran before this release. With ``serviceDesiredCounts`` (the pipeline always passes it
  with the pins), each service also keeps the count it runs at now, so after a bootstrap run that failed before
  DeployServices, the next DeployInfra doesn't start the never-migrated revisions; DeployServices sets the real
  counts (the ``<Svc>DesiredCount`` outputs, always the spec counts).
- ``bootstrap=true`` (first deploy, no pins): services reference the new revision but are created with
  ``DesiredCount`` 0, so nothing runs against the not-yet-migrated database; DeployServices sets the real counts
  (the ``<Svc>DesiredCount`` outputs) after Migrate.

Pins win when both are given. Replaced revisions are retained (not deregistered), so a pinned revision stays
ACTIVE for scaling, updates and circuit-breaker rollbacks.
"""

from __future__ import annotations

import aws_cdk as cdk
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_ecs as ecs
from aws_cdk import aws_iam as iam
from aws_cdk import aws_logs as logs
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_servicediscovery as servicediscovery
from constructs import Construct

from .alarms import OpsAlarms
from .auth_stack import DbOpsAuth
from .context import DbOpsContext
from .data_stack import ALLOCATED_STORAGE_GIB, DB_NAME, DbOpsData
from .ecr_stack import DbOpsEcr
from .edge import Edge
from .network import Network, import_network
from .policies import cognito_admin_document, policy_document
from .services import (
    CALLERS,
    LLM_SECRET_NAME,
    NAMESPACE,
    SERVICE_PORT,
    SMOKE_PROBE,
    SPECS,
    ServiceSpec,
    check_service_context,
    environment,
)

INTERNAL_TOKEN_SECRET_NAME = "dbops/internal-token"
MIGRATE_FAMILY = "dbops-migrate"
SMOKE_FAMILY = "dbops-smoke"
PORT_MAPPING_NAME = "http"
LOG_RETENTION = logs.RetentionDays.ONE_MONTH


def _camel(name: str) -> str:
    return name.title().replace("-", "")


class DbOpsApp(cdk.Stack):
    """Exposes ``cluster``, ``services``, ``task_definitions``, ``security_groups``, ``task_roles`` (by service
    name), ``migrate_task_definition``, ``migrate_security_group``, ``smoke_task_definition``,
    ``smoke_security_group``, ``edge`` and ``alarms``."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str = "DbOpsApp",
        *,
        ctx: DbOpsContext,
        ecr: DbOpsEcr,
        data: DbOpsData,
        auth: DbOpsAuth,
        **kwargs,
    ) -> None:
        check_service_context(ctx)
        super().__init__(scope, construct_id, env=ctx.env, **kwargs)
        self.ctx = ctx
        # An imported VPC is looked up here too (plain IDs, no cross-stack reference); a created one is DbOpsData's.
        self.network: Network = data.network if ctx.create_vpc else import_network(self, ctx)
        vpc = self.network.vpc
        app_subnets = ec2.SubnetSelection(subnets=self.network.app_subnets)

        self.cluster = ecs.Cluster(
            self,
            "Cluster",
            vpc=vpc,
            cluster_name="dbops",
            default_cloud_map_namespace=ecs.CloudMapNamespaceOptions(
                name=NAMESPACE,
                type=servicediscovery.NamespaceType.HTTP,
                use_for_service_connect=True,
            ),
            # RunningTaskCount / DesiredTaskCount for the running-below-desired alarms
            container_insights_v2=ecs.ContainerInsights.ENABLED,
        )

        # ---------------------------------------------------------------- secrets
        self.internal_token = secretsmanager.Secret(
            self,
            "InternalToken",
            secret_name=INTERNAL_TOKEN_SECRET_NAME,
            description="DBOPS_INTERNAL_TOKEN: agent-api -> health-analytics only (login design §5.4)",
            generate_secret_string=secretsmanager.SecretStringGenerator(exclude_punctuation=True, password_length=48),
        )
        secret_table = {
            "DBOPS_INTERNAL_TOKEN": ecs.Secret.from_secrets_manager(self.internal_token),
        }
        db_secrets = {
            "DB_USER": ecs.Secret.from_secrets_manager(data.db_secret, "username"),
            "DB_PASSWORD": ecs.Secret.from_secrets_manager(data.db_secret, "password"),
        }
        db_env = {
            "DB_HOST": data.db.db_instance_endpoint_address,
            "DB_PORT": data.db.db_instance_endpoint_port,
            "DB_NAME": DB_NAME,
        }
        cognito_env = {
            "COGNITO_USER_POOL_ID": auth.pool.user_pool_id,
            "COGNITO_APP_CLIENT_ID": auth.client.user_pool_client_id,
            "COGNITO_REGION": ctx.region,
        }

        # ---------------------------------------------------------------- services
        self.services: dict[str, ecs.FargateService] = {}
        self.task_definitions: dict[str, ecs.FargateTaskDefinition] = {}
        self.security_groups: dict[str, ec2.SecurityGroup] = {}
        self.task_roles: dict[str, iam.Role] = {}

        for spec in SPECS:
            sg = ec2.SecurityGroup(
                self,
                f"{_camel(spec.name)}Sg",
                vpc=vpc,
                description=f"DB Ops {spec.name} tasks",
                allow_all_outbound=True,  # AWS APIs in every managed region, the LLM provider, ECR (via NAT)
            )
            self.security_groups[spec.name] = sg
            if spec.db:
                data.allow_from(sg)

            role = self._task_role(spec, auth)
            execution_role = self._one_off_role(f"{_camel(spec.name)}ExecutionRole", f"{spec.family}-exec",
                                                f"DB Ops {spec.name} task execution role")
            if spec.name == "agent-api":
                # Transitional, remove in the next release: the revision before LLM_SECRET_ID injected LLM_API_KEY
                # from this secret through this shared execution role, and a rollback to it, or a task replacement
                # between DeployInfra and DeployServices, still has to start.
                secretsmanager.Secret.from_secret_name_v2(
                    self, "LegacyLlmApiKey", LLM_SECRET_NAME).grant_read(execution_role)
            secrets = {name: secret_table[name] for name in spec.secrets}
            if spec.db:
                secrets |= db_secrets
            task_def = self._task_definition(
                family=spec.family,
                construct_name=_camel(spec.name),
                cpu=spec.cpu,
                memory=spec.memory,
                role=role,
                execution_role=execution_role,
                image=ecs.ContainerImage.from_ecr_repository(ecr.repos[spec.name], tag=ctx.image_tag),
                environment=environment(spec, ctx, cognito=cognito_env, db=db_env),
                secrets=secrets,
                container_name=spec.name,
                port=spec.port,
                health_check=ecs.HealthCheck(
                    command=spec.health_check_command(),
                    interval=cdk.Duration.seconds(30),
                    timeout=cdk.Duration.seconds(5),
                    retries=3,
                    start_period=cdk.Duration.seconds(spec.health_start_period_s),
                ),
            )
            self.services[spec.name] = self._service(spec, task_def, sg, app_subnets)

        for target, callers in CALLERS.items():
            for caller in callers:
                self.security_groups[target].add_ingress_rule(
                    self.security_groups[caller], ec2.Port.tcp(SERVICE_PORT), f"{target} from {caller}"
                )

        # ---------------------------------------------------------------- load balancer, WAF, alarms
        self.edge = Edge(self, "Edge", ctx=ctx, network=self.network, auth=auth, frontend=self.services["frontend"])
        self.alarms = OpsAlarms(
            self,
            "Alarms",
            cluster=self.cluster,
            services=self.services,
            db=data.db,
            allocated_storage_gib=ALLOCATED_STORAGE_GIB,
            load_balancer=self.edge.load_balancer,
            frontend_target_group=self.edge.frontend_target_group,
        )

        # ---------------------------------------------------------------- migrate (run by the pipeline)
        self.migrate_security_group = ec2.SecurityGroup(
            self, "MigrateSg", vpc=vpc, description="DB Ops dbops-migrate task", allow_all_outbound=True
        )
        data.allow_from(self.migrate_security_group)
        self.migrate_task_definition = self._task_definition(
            family=MIGRATE_FAMILY,
            construct_name="Migrate",
            cpu=256,
            memory=512,
            role=self._one_off_role("MigrateTaskRole", f"{MIGRATE_FAMILY}-task", "dbops-migrate: no AWS permissions"),
            execution_role=self._one_off_role("MigrateExecutionRole", f"{MIGRATE_FAMILY}-exec",
                                              "dbops-migrate: pull the image, write logs, read the DB secret"),
            image=ecs.ContainerImage.from_ecr_repository(ecr.repos["agent-api"], tag=ctx.image_tag),
            environment=dict(db_env),
            secrets=dict(db_secrets),
            container_name="migrate",
            command=["dbops-migrate"],
        )

        # ---------------------------------------------------------------- smoke probe (run by the pipeline)
        # A one-off task can't use Service Connect names, so the pipeline's smoke.sh passes the backends' task IPs
        # (SMOKE_URLS) and this task GETs each /healthz. No AWS permissions, no secrets.
        self.smoke_security_group = ec2.SecurityGroup(
            self, "SmokeSg", vpc=vpc, description="DB Ops pipeline smoke probe", allow_all_outbound=True
        )
        for target in CALLERS:
            self.security_groups[target].add_ingress_rule(
                self.smoke_security_group, ec2.Port.tcp(SERVICE_PORT), f"{target} from the pipeline smoke probe"
            )
        self.smoke_task_definition = self._task_definition(
            family=SMOKE_FAMILY,
            construct_name="Smoke",
            cpu=256,
            memory=512,
            role=self._one_off_role("SmokeTaskRole", f"{SMOKE_FAMILY}-task", "dbops-smoke: no AWS permissions"),
            execution_role=self._one_off_role("SmokeExecutionRole", f"{SMOKE_FAMILY}-exec",
                                              "dbops-smoke: pull the image, write logs"),
            image=ecs.ContainerImage.from_ecr_repository(ecr.repos["agent-api"], tag=ctx.image_tag),
            environment={},
            secrets={},
            container_name="smoke",
            command=["python", "-c", SMOKE_PROBE],
        )

        self._outputs()

    # -------------------------------------------------------------------- building blocks

    def _task_role(self, spec: ServiceSpec, auth: DbOpsAuth) -> iam.Role:
        inline: dict[str, iam.PolicyDocument] = {}
        if spec.name != "frontend":  # the frontend has no AWS permissions
            inline[spec.name] = policy_document(spec.name, self.ctx)
        if spec.name == "executor":
            inline["cognito-admin"] = cognito_admin_document(auth.pool.user_pool_arn)
        role = iam.Role(
            self,
            f"{_camel(spec.name)}TaskRole",
            role_name=f"{spec.family}-task",  # fixed: the pipeline's DeployServices passes exactly this role
            assumed_by=iam.ServicePrincipal("ecs-tasks.amazonaws.com"),
            description=f"DB Ops {spec.name} task role",
            inline_policies=inline or None,
        )
        self.task_roles[spec.name] = role
        return role

    def _one_off_role(self, construct_id: str, role_name: str, description: str) -> iam.Role:
        """Fixed role names, so the pipeline's iam:PassRole names exactly these (fix I6): the one-off tasks' roles,
        and the services' execution roles (UpdateService to a new revision passes both of a service's roles)."""
        return iam.Role(self, construct_id, role_name=role_name, description=description,
                        assumed_by=iam.ServicePrincipal("ecs-tasks.amazonaws.com"))

    def _task_definition(
        self,
        *,
        family: str,
        construct_name: str,
        cpu: int,
        memory: int,
        role: iam.IRole,
        execution_role: iam.IRole | None = None,
        image: ecs.ContainerImage,
        environment: dict[str, str],
        secrets: dict[str, ecs.Secret],
        container_name: str,
        port: int | None = None,
        health_check: ecs.HealthCheck | None = None,
        command: list[str] | None = None,
    ) -> ecs.FargateTaskDefinition:
        log_group = logs.LogGroup(self, f"{construct_name}Logs", retention=LOG_RETENTION)
        task_def = ecs.FargateTaskDefinition(
            self,
            f"{construct_name}TaskDef",
            family=family,
            cpu=cpu,
            memory_limit_mib=memory,
            task_role=role,
            execution_role=execution_role,  # None: CDK creates one
        )
        # Keep replaced revisions ACTIVE: a service stays pinned to its revision until the pipeline rolls it.
        task_def.node.default_child.apply_removal_policy(cdk.RemovalPolicy.RETAIN)
        task_def.add_container(
            container_name,
            image=image,
            environment=environment,
            secrets=secrets,
            logging=ecs.LogDriver.aws_logs(stream_prefix=container_name, log_group=log_group),
            port_mappings=(
                [ecs.PortMapping(name=PORT_MAPPING_NAME, container_port=port, app_protocol=ecs.AppProtocol.http)]
                if port else None
            ),
            health_check=health_check,
            command=command,  # None keeps the image's CMD (the frontend's preflight + Streamlit)
        )
        self.task_definitions[family.removeprefix("dbops-")] = task_def
        return task_def

    def _service(
        self,
        spec: ServiceSpec,
        task_def: ecs.FargateTaskDefinition,
        sg: ec2.ISecurityGroup,
        subnets: ec2.SubnetSelection,
    ) -> ecs.FargateService:
        sc_services = (
            [ecs.ServiceConnectService(port_mapping_name=PORT_MAPPING_NAME, dns_name=spec.name,
                                       port=SERVICE_PORT, discovery_name=spec.name)]
            if spec.service_connect_server else None
        )
        service = ecs.FargateService(
            self,
            f"{_camel(spec.name)}Service",
            cluster=self.cluster,
            task_definition=task_def,
            service_name=spec.name,
            desired_count=spec.desired,
            security_groups=[sg],
            vpc_subnets=subnets,
            assign_public_ip=False,
            circuit_breaker=ecs.DeploymentCircuitBreaker(enable=True, rollback=True),
            min_healthy_percent=spec.min_healthy_percent,
            max_healthy_percent=spec.max_healthy_percent,
            service_connect_configuration=ecs.ServiceConnectProps(services=sc_services),
        )
        cfn_service: ecs.CfnService = service.node.default_child
        pinned = self.ctx.service_task_definition_arns.get(spec.name)
        if pinned:
            # Escape hatch (module docstring): the revision the service runs now, never the new one.
            cfn_service.add_property_override("TaskDefinition", pinned)
            count = self.ctx.service_desired_counts.get(spec.name)
            if count is not None:
                # ...and the count it runs at now (0 after a failed bootstrap run): only DeployServices scales.
                cfn_service.add_property_override("DesiredCount", count)
        elif self.ctx.bootstrap:
            cfn_service.add_property_override("DesiredCount", 0)
        return service

    def _outputs(self) -> None:
        """What DeployServices needs to roll exactly the revisions this run registered."""
        cdk.CfnOutput(self, "ClusterName", value=self.cluster.cluster_name)
        for spec in SPECS:
            name = _camel(spec.name)
            cdk.CfnOutput(self, f"{name}ServiceName", value=self.services[spec.name].service_name)
            cdk.CfnOutput(self, f"{name}TaskDefinitionArn", value=self.task_definitions[spec.name].task_definition_arn)
            cdk.CfnOutput(self, f"{name}DesiredCount", value=str(spec.desired))
        cdk.CfnOutput(self, "MigrateTaskDefinitionArn", value=self.migrate_task_definition.task_definition_arn)
        cdk.CfnOutput(self, "MigrateSecurityGroupId", value=self.migrate_security_group.security_group_id)
        cdk.CfnOutput(self, "SmokeTaskDefinitionArn", value=self.smoke_task_definition.task_definition_arn)
        cdk.CfnOutput(self, "SmokeSecurityGroupId", value=self.smoke_security_group.security_group_id)
        # scripts/self-signed-cert.sh takes this name, and it becomes -c lbDnsName (deployment design §5.4)
        cdk.CfnOutput(self, "LoadBalancerDnsName", value=self.edge.load_balancer.load_balancer_dns_name)
        cdk.CfnOutput(self, "AppSubnetIds", value=",".join(s.subnet_id for s in self.network.app_subnets))

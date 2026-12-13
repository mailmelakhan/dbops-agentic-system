"""DbOpsPipeline (deployment design §6, §6.1; rulings R6/R7): a plain CodePipeline V2, not the CDK Pipelines library,
so every deploy, including this stack's own update, happens after the manual approval.

Stages, in this exact order: Source, Test, Build, Approve, StillLatest, DeployInfra, Migrate, DeployServices, RePin,
Smoke. QUEUED mode: runs go through in commit order, and a run waiting at Approve holds newer runs behind it.

What each step runs lives in the repository (``infra/buildspecs/*.yml`` and ``infra/scripts/*.sh``). The boundary
that keeps anything from deploying before Approve is IAM, not the buildspecs (a commit's own code runs in Test and
Build): the pre-approval projects can push images and read (the five stacks' templates, ``ecs:DescribeServices``),
never assume a CDK bootstrap role (not even the account-wide read-only lookup role), write the pipeline's artifact
bucket (which holds approved runs' sources), run or update ECS tasks, or pass a role. Build writes the diff to its
own bucket.

Context: the pipeline's ``cdk`` commands read the operator's values from the committed ``infra/cdk.context.json``
(``scripts/prepare_context.sh`` strips the per-run keys) and add ``imageTag`` and the R6 pins or ``bootstrap=true``
(``scripts/service_pins.sh``). The few values the scripts need at run time (public host, Cognito host, ops topic)
are set here from the same context, so they change when DeployInfra updates this stack.

This stack never references DbOpsApp (only names: cluster ``dbops``, families ``dbops-*``, stack ``DbOpsApp``), so
the operator can deploy it with DbOpsEcr before DbOpsApp exists.
"""

from __future__ import annotations

import aws_cdk as cdk
from aws_cdk import aws_codebuild as codebuild
from aws_cdk import aws_codeconnections as codeconnections
from aws_cdk import aws_codepipeline as codepipeline
from aws_cdk import aws_codepipeline_actions as cpactions
from aws_cdk import aws_iam as iam
from aws_cdk import aws_s3 as s3
from constructs import Construct

from .alarms import TOPIC_NAME
from .auth_stack import domain_prefix
from .context import SERVICE_NAMES, DbOpsContext
from .ecr_stack import DbOpsEcr

GITHUB_OWNER = "mailmelakhan"
GITHUB_REPO = "dbops-agentic-system"
BRANCH = "main"
PIPELINE_NAME = "dbops"
CLUSTER_NAME = "dbops"  # app_stack.DbOpsApp's cluster
APP_STACK_NAME = "DbOpsApp"
ALL_STACKS = ("DbOpsEcr", "DbOpsData", "DbOpsAuth", "DbOpsApp", "DbOpsPipeline")
# The one-off tasks' roles (app_stack.py names them), the only roles the pipeline may pass (fix I6).
# The four services' roles too: DeployServices' UpdateService to a new task definition passes them.
SERVICE_FAMILIES = tuple(f"dbops-{name}" for name in SERVICE_NAMES)
TASK_ROLES = {family: (f"{family}-task", f"{family}-exec")
              for family in ("dbops-migrate", "dbops-smoke", *SERVICE_FAMILIES)}
# Seconds: the scripts' wait for a one-off task, then for its stop; the projects' timeouts cover both (fix I5).
TASK_TIMEOUTS = {"Migrate": (2400, 300), "Smoke": (600, 300)}
CDK_QUALIFIER = "hnb659fds"  # the default `cdk bootstrap` qualifier
BUILD_IMAGE = codebuild.LinuxBuildImage.STANDARD_7_0

STAGES = ("Source", "Test", "Build", "Approve", "StillLatest", "DeployInfra", "Migrate", "DeployServices", "RePin",
          "Smoke")


def _partition(region: str) -> str:
    if region.startswith("cn-"):
        return "aws-cn"
    if region.startswith("us-gov-"):
        return "aws-us-gov"
    return "aws"


class DbOpsPipeline(cdk.Stack):
    """Exposes ``pipeline``, ``connection`` and ``projects`` (by stage name)."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str = "DbOpsPipeline",
        *,
        ctx: DbOpsContext,
        ecr: DbOpsEcr,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, env=ctx.env, **kwargs)
        self.ctx = ctx
        account, region = ctx.account, ctx.region
        self._arn_prefix = f"arn:{_partition(region)}"

        # The cdk diff for the approver (fix I2: never the pipeline's artifact bucket).
        self.diff_bucket = s3.Bucket(
            self,
            "DiffBucket",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            lifecycle_rules=[s3.LifecycleRule(expiration=cdk.Duration.days(90))],
        )

        # Created PENDING; an operator authorises it once in the console (Settings > Connections).
        self.connection = codeconnections.CfnConnection(
            self, "GitHubConnection", connection_name="dbops-github", provider_type="GitHub"
        )
        self.pipeline = codepipeline.Pipeline(
            self,
            "Pipeline",
            pipeline_name=PIPELINE_NAME,
            pipeline_type=codepipeline.PipelineType.V2,
            execution_mode=codepipeline.ExecutionMode.QUEUED,
            cross_account_keys=False,
            restart_execution_on_update=False,  # DeployInfra updates this stack mid-run
        )

        source_output = codepipeline.Artifact("Source")
        source = cpactions.CodeStarConnectionsSourceAction(
            action_name="GitHub",
            owner=GITHUB_OWNER,
            repo=GITHUB_REPO,
            branch=BRANCH,
            connection_arn=self.connection.attr_connection_arn,
            output=source_output,
            variables_namespace="SourceVariables",
            trigger_on_push=True,
        )
        commit_sha = source.variables.commit_id

        # ------------------------------------------------------------------ projects
        p = self._project
        self.projects: dict[str, codebuild.PipelineProject] = {
            "Test": p("Test", "test", privileged=True, compute=codebuild.ComputeType.MEDIUM),
            "Build": p("Build", "build", privileged=True, compute=codebuild.ComputeType.MEDIUM, env={
                "DIFF_BUCKET": self.diff_bucket.bucket_name,
                "DBOPS_ACCOUNT": account,
            }),
            "StillLatest": p("StillLatest", "still_latest"),
            "DeployInfra": p("DeployInfra", "deploy_infra", timeout=cdk.Duration.hours(2)),  # a first RDS create
            "Migrate": p("Migrate", "migrate", **self._task_wait("Migrate")),
            "DeployServices": p("DeployServices", "deploy_services", timeout=cdk.Duration.hours(1)),
            "RePin": p("RePin", "repin", timeout=cdk.Duration.hours(1)),
            "Smoke": p("Smoke", "smoke", **self._task_wait("Smoke", env={
                "OPS_TOPIC_ARN": self._arn("sns", TOPIC_NAME),
                "COGNITO_HOST": f"{domain_prefix(ctx)}.auth.{region}.amazoncognito.com",
                "DBOPS_PUBLIC_HOST": ctx.public_host or "",  # empty: no certificate yet, skip the ALB check
                # only the self-signed step (certificateArn + lbDnsName, no domainName) skips TLS verification
                "DBOPS_SELF_SIGNED": "true" if ctx.public_host and not ctx.domain_name else "false",
            })),
        }
        self._grant(ecr)

        # ------------------------------------------------------------------ stages
        def build_action(stage: str, **kwargs) -> cpactions.CodeBuildAction:
            env = {"COMMIT_SHA": codebuild.BuildEnvironmentVariable(value=commit_sha),
                   "PIPELINE_EXECUTION_ID": codebuild.BuildEnvironmentVariable(
                       value="#{codepipeline.PipelineExecutionId}")}
            env |= kwargs.pop("env", {})
            return cpactions.CodeBuildAction(action_name=stage, project=self.projects[stage], input=source_output,
                                             environment_variables=env, **kwargs)

        build = build_action(
            "Build",
            variables_namespace="BuildVariables",  # no output artifact: Build only reads the artifact bucket
            env={"COMMIT_MESSAGE": codebuild.BuildEnvironmentVariable(value=source.variables.commit_message)},
        )
        approve = cpactions.ManualApprovalAction(
            action_name="Approve",
            additional_information=(
                f"Deploy commit {commit_sha}: #{{BuildVariables.COMMIT_TITLE}} "
                f"(https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/commit/{commit_sha}). "
                "The link below is this run's cdk diff."
            ),
            external_entity_link=build.variable("DIFF_URL"),
        )
        actions: dict[str, codepipeline.IAction] = {
            "Source": source,
            "Test": build_action("Test"),
            "Build": build,
            "Approve": approve,
            **{s: build_action(s) for s in STAGES[4:]},
        }
        for stage in STAGES:
            self.pipeline.add_stage(stage_name=stage, actions=[actions[stage]])
        # CDK grants codestar-connections:UseConnection; the connection's ARN is a codeconnections one, so grant
        # the new prefix too.
        source_role: iam.Role = self.pipeline.node.find_child("Source").node.find_child("GitHub").node.find_child(
            "CodePipelineActionRole")
        source_role.add_to_policy(iam.PolicyStatement(actions=["codeconnections:UseConnection"],
                                                      resources=[self.connection.attr_connection_arn]))

    # -------------------------------------------------------------------- building blocks

    def _project(
        self,
        stage: str,
        buildspec: str,
        *,
        privileged: bool = False,
        compute: codebuild.ComputeType = codebuild.ComputeType.SMALL,
        env: dict[str, str] | None = None,
        timeout: cdk.Duration | None = None,
    ) -> codebuild.PipelineProject:
        return codebuild.PipelineProject(
            self,
            f"{stage}Project",
            project_name=f"dbops-{buildspec.replace('_', '-')}",
            build_spec=codebuild.BuildSpec.from_source_filename(f"infra/buildspecs/{buildspec}.yml"),
            environment=codebuild.BuildEnvironment(build_image=BUILD_IMAGE, compute_type=compute,
                                                   privileged=privileged),  # only Test and Build run Docker
            environment_variables={k: codebuild.BuildEnvironmentVariable(value=v) for k, v in (env or {}).items()},
            timeout=timeout,
        )

    def _task_wait(self, stage: str, env: dict[str, str] | None = None) -> dict:
        task_s, stop_s = TASK_TIMEOUTS[stage]
        return {
            "env": {**(env or {}), "TASK_TIMEOUT_SECONDS": str(task_s), "STOP_TIMEOUT_SECONDS": str(stop_s)},
            "timeout": cdk.Duration.minutes((task_s + stop_s) // 60 + 15),
        }

    def _arn(self, service: str, resource: str, *, region: bool = True) -> str:
        return f"{self._arn_prefix}:{service}:{self.ctx.region if region else ''}:{self.ctx.account}:{resource}"

    def _cdk_role(self, kind: str) -> str:
        name = f"cdk-{CDK_QUALIFIER}-{kind}-role-{self.ctx.account}-{self.ctx.region}"
        return self._arn("iam", f"role/{name}", region=False)

    def _allow(self, stage: str, actions: list[str], resources: list[str], conditions: dict | None = None) -> None:
        self.projects[stage].add_to_role_policy(
            iam.PolicyStatement(actions=actions, resources=resources, conditions=conditions)
        )

    def _grant(self, ecr: DbOpsEcr) -> None:
        """Least privilege per stage: the stacks, ECR repositories, ECS cluster and task definitions involved."""
        cluster = self._arn("ecs", f"cluster/{CLUSTER_NAME}")
        services = [self._arn("ecs", f"service/{CLUSTER_NAME}/{s}") for s in SERVICE_NAMES]
        tasks = self._arn("ecs", f"task/{CLUSTER_NAME}/*")
        app_stack = self._arn("cloudformation", f"stack/{APP_STACK_NAME}/*")
        in_cluster = {"ArnEquals": {"ecs:cluster": cluster}}

        def pass_roles(family: str) -> tuple:
            """Exactly that task's task and execution roles, only to ECS tasks (fix I6)."""
            return (["iam:PassRole"], [self._arn("iam", f"role/{r}", region=False) for r in TASK_ROLES[family]],
                    {"StringEquals": {"iam:PassedToService": "ecs-tasks.amazonaws.com"}})
        network_checks = (["ec2:DescribeSubnets", "ec2:DescribeRouteTables"], ["*"])  # checks.py at synth

        # Test and StillLatest: no AWS permissions beyond the defaults (logs, the source artifact).

        # Build: push the four images; synth (network checks, pins) and diff against the deployed templates with its
        # own read-only rights (fix I3: no bootstrap role); write the diff to its own bucket (fix I2).
        for repo in ecr.repos.values():
            repo.grant_pull_push(self.projects["Build"])
            repo.grant(self.projects["Build"], "ecr:DescribeImages")
        self._allow("Build", ["cloudformation:GetTemplate", "cloudformation:DescribeStacks"],
                    [self._arn("cloudformation", f"stack/{name}/*") for name in ALL_STACKS])
        self._allow("Build", ["ssm:GetParameter"], [self._arn("ssm", f"parameter/cdk-bootstrap/{CDK_QUALIFIER}/version")])
        self._allow("Build", *network_checks)
        self._allow("Build", ["ecs:DescribeServices"], services)
        self._allow("Build", ["s3:PutObject"], [self.diff_bucket.arn_for_objects("cdk-diff/*")])

        # StillLatest: is this still the newest execution (fix I4)?
        self._allow("StillLatest", ["codepipeline:ListPipelineExecutions"], [self._arn("codepipeline", PIPELINE_NAME)])

        # DeployInfra and RePin: cdk deploy through the bootstrap roles.
        for stage, kinds in (("DeployInfra", ("deploy", "file-publishing", "image-publishing", "lookup")),
                             ("RePin", ("deploy", "file-publishing", "lookup"))):
            self._allow(stage, ["sts:AssumeRole"], [self._cdk_role(k) for k in kinds])
            self._allow(stage, *network_checks)
            self._allow(stage, ["ecs:DescribeServices"], services)

        # Migrate: run dbops-migrate in the cluster (never two at once), wait for it, stop it on timeout (fix I5).
        self._allow("Migrate", ["cloudformation:DescribeStacks"], [app_stack])
        self._allow("Migrate", ["ecs:ListTasks"], ["*"], in_cluster)
        self._allow("Migrate", ["ecs:RunTask"], [self._arn("ecs", "task-definition/dbops-migrate:*")], in_cluster)
        self._allow("Migrate", ["ecs:DescribeTasks", "ecs:StopTask"], [tasks])
        self._allow("Migrate", *pass_roles("dbops-migrate"))

        # DeployServices: roll the four services.
        self._allow("DeployServices", ["cloudformation:DescribeStacks"], [app_stack])
        self._allow("DeployServices", ["ecs:UpdateService", "ecs:DescribeServices"], services)
        for family in SERVICE_FAMILIES:
            self._allow("DeployServices", *pass_roles(family))

        # Smoke: find the backends' task IPs, run dbops-smoke, alert.
        self._allow("Smoke", ["cloudformation:DescribeStacks"], [app_stack])
        self._allow("Smoke", ["ecs:ListTasks"], ["*"], in_cluster)
        self._allow("Smoke", ["ecs:DescribeTasks", "ecs:StopTask"], [tasks])
        self._allow("Smoke", ["ecs:RunTask"], [self._arn("ecs", "task-definition/dbops-smoke:*")], in_cluster)
        self._allow("Smoke", *pass_roles("dbops-smoke"))
        self._allow("Smoke", ["sns:Publish"], [self._arn("sns", TOPIC_NAME)])

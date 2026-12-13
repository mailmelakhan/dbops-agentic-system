"""DbOpsPipeline (deployment design §6, §6.1; rulings R6/R7): a plain CodePipeline V2, not the CDK Pipelines library,
so every deploy, including this stack's own update, happens after the manual approval.

Stages, in this exact order: Source, Test, Build, Approve, StillLatest, DeployInfra, Migrate, DeployServices, RePin,
Smoke. QUEUED mode: runs go through in commit order, and a run waiting at Approve holds newer runs behind it.

What each step runs lives in the repository (``infra/buildspecs/*.yml`` and ``infra/scripts/*.sh``). The boundary
that keeps anything from deploying before Approve is IAM, not the buildspecs (a commit's own code runs in Test and
Build): the pre-approval projects can push images and read (the CDK lookup role, ``ecs:DescribeServices``), never
assume the CDK deploy role, run or update ECS tasks, or pass a role.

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
                "ARTIFACT_BUCKET": self.pipeline.artifact_bucket.bucket_name,
                "DBOPS_ACCOUNT": account,
            }),
            "StillLatest": p("StillLatest", "still_latest"),
            "DeployInfra": p("DeployInfra", "deploy_infra", timeout=cdk.Duration.hours(2)),  # a first RDS create
            "Migrate": p("Migrate", "migrate"),
            "DeployServices": p("DeployServices", "deploy_services", timeout=cdk.Duration.hours(1)),
            "RePin": p("RePin", "repin", timeout=cdk.Duration.hours(1)),
            "Smoke": p("Smoke", "smoke", env={
                "OPS_TOPIC_ARN": self._arn("sns", TOPIC_NAME),
                "COGNITO_HOST": f"{domain_prefix(ctx)}.auth.{region}.amazoncognito.com",
                "DBOPS_PUBLIC_HOST": ctx.public_host or "",  # empty: no certificate yet, skip the ALB check
            }),
        }
        self._grant(ecr)

        # ------------------------------------------------------------------ stages
        def build_action(stage: str, **kwargs) -> cpactions.CodeBuildAction:
            env = {"COMMIT_SHA": codebuild.BuildEnvironmentVariable(value=commit_sha)}
            env |= kwargs.pop("env", {})
            return cpactions.CodeBuildAction(action_name=stage, project=self.projects[stage], input=source_output,
                                             environment_variables=env, **kwargs)

        build = build_action(
            "Build",
            outputs=[codepipeline.Artifact("CdkDiff")],
            variables_namespace="BuildVariables",
            env={"COMMIT_MESSAGE": codebuild.BuildEnvironmentVariable(value=source.variables.commit_message)},
        )
        approve = cpactions.ManualApprovalAction(
            action_name="Approve",
            additional_information=(
                f"Deploy commit {commit_sha} by #{{BuildVariables.COMMIT_AUTHOR}}: "
                f"#{{BuildVariables.COMMIT_TITLE}} "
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
        # DbOpsApp's task and execution roles (CDK names them DbOpsApp-<id>-<suffix>), only to ECS tasks
        pass_app_roles = (["iam:PassRole"], [self._arn("iam", f"role/{APP_STACK_NAME}-*", region=False)],
                          {"StringEquals": {"iam:PassedToService": "ecs-tasks.amazonaws.com"}})
        network_checks = (["ec2:DescribeSubnets", "ec2:DescribeRouteTables"], ["*"])  # checks.py at synth

        # Test and StillLatest: no AWS permissions beyond the defaults (logs, the source artifact).

        # Build: push the four images, read-only synth and diff (lookup role), read the pins, save the diff.
        for repo in ecr.repos.values():
            repo.grant_pull_push(self.projects["Build"])
            repo.grant(self.projects["Build"], "ecr:DescribeImages")
        self._allow("Build", ["sts:AssumeRole"], [self._cdk_role("lookup")])
        self._allow("Build", *network_checks)
        self._allow("Build", ["ecs:DescribeServices"], services)
        self.pipeline.artifact_bucket.grant_put(self.projects["Build"], "cdk-diff/*")

        # DeployInfra and RePin: cdk deploy through the bootstrap roles.
        for stage, kinds in (("DeployInfra", ("deploy", "file-publishing", "image-publishing", "lookup")),
                             ("RePin", ("deploy", "file-publishing", "lookup"))):
            self._allow(stage, ["sts:AssumeRole"], [self._cdk_role(k) for k in kinds])
            self._allow(stage, *network_checks)
            self._allow(stage, ["ecs:DescribeServices"], services)

        # Migrate: run dbops-migrate in the cluster and wait for it.
        self._allow("Migrate", ["cloudformation:DescribeStacks"], [app_stack])
        self._allow("Migrate", ["ecs:RunTask"], [self._arn("ecs", "task-definition/dbops-migrate:*")], in_cluster)
        self._allow("Migrate", ["ecs:DescribeTasks"], [tasks])
        self._allow("Migrate", *pass_app_roles)

        # DeployServices: roll the four services.
        self._allow("DeployServices", ["cloudformation:DescribeStacks"], [app_stack])
        self._allow("DeployServices", ["ecs:UpdateService", "ecs:DescribeServices"], services)

        # Smoke: find the backends' task IPs, run dbops-smoke, alert.
        self._allow("Smoke", ["cloudformation:DescribeStacks"], [app_stack])
        self._allow("Smoke", ["ecs:ListTasks"], ["*"], in_cluster)
        self._allow("Smoke", ["ecs:DescribeTasks"], [tasks])
        self._allow("Smoke", ["ecs:RunTask"], [self._arn("ecs", "task-definition/dbops-smoke:*")], in_cluster)
        self._allow("Smoke", *pass_app_roles)
        self._allow("Smoke", ["sns:Publish"], [self._arn("sns", TOPIC_NAME)])

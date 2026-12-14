"""The ``/logout`` target (login design §5.2): a small Lambda behind the HTTPS listener that expires the load
balancer's session cookies and redirects to Cognito's ``/logout`` (handler: ``infra/lambda/logout/index.py``)."""

from __future__ import annotations

from pathlib import Path

import aws_cdk as cdk
from aws_cdk import aws_elasticloadbalancingv2 as elbv2
from aws_cdk import aws_elasticloadbalancingv2_targets as elbv2_targets
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from constructs import Construct

from .auth_stack import DbOpsAuth

HANDLER_DIR = Path(__file__).parents[1] / "lambda" / "logout"


RESERVED_CONCURRENCY = 5


class LogoutFunction(Construct):
    """Exposes ``function`` and ``target_group`` (a Lambda target group with multi-value headers).

    ``reserve_concurrency=False`` (the free plan) leaves the function unbounded: a new or free-plan account has a
    concurrency limit of 10, all of which must stay unreserved, so any reservation fails the deploy. WAF's rate rule
    still sits in front of /logout."""

    def __init__(self, scope: Construct, construct_id: str, *, auth: DbOpsAuth, host: str,
                 reserve_concurrency: bool = True) -> None:
        super().__init__(scope, construct_id)
        log_group = logs.LogGroup(self, "Logs", retention=logs.RetentionDays.ONE_MONTH)
        self.function = lambda_.Function(
            self,
            "Function",
            description="DB Ops /logout: expire the load balancer session, then Cognito /logout",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="index.handler",
            code=lambda_.Code.from_asset(str(HANDLER_DIR), exclude=["__pycache__", "*.pyc"]),
            environment={
                "COGNITO_BASE_URL": auth.domain.base_url(),
                "COGNITO_CLIENT_ID": auth.client.user_pool_client_id,
                "APP_HOST": host,
            },
            memory_size=128,
            timeout=cdk.Duration.seconds(5),
            # unauthenticated path: never drain the account's concurrency
            reserved_concurrent_executions=RESERVED_CONCURRENCY if reserve_concurrency else None,
            log_group=log_group,
        )
        self.target_group = elbv2.ApplicationTargetGroup(
            self, "TargetGroup", targets=[elbv2_targets.LambdaTarget(self.function)]
        )
        # Several Set-Cookie headers only survive in multi-value mode (see the handler's docstring).
        self.target_group.set_attribute("lambda.multi_value_headers.enabled", "true")

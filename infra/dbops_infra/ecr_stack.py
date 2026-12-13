"""DbOpsEcr: one ECR repository per service (spec §5.1). Its own stack so it exists before the first image push."""

from __future__ import annotations

import aws_cdk as cdk
from aws_cdk import aws_ecr as ecr
from constructs import Construct

SERVICES = ("frontend", "agent-api", "executor", "health-analytics")
KEEP_IMAGES = 20


class DbOpsEcr(cdk.Stack):
    """Exposes ``repos``: ``frontend|agent-api|executor|health-analytics`` -> ``ecr.Repository``."""

    def __init__(self, scope: Construct, construct_id: str = "DbOpsEcr", **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        self.repos: dict[str, ecr.Repository] = {
            service: ecr.Repository(
                self,
                f"{service.title().replace('-', '')}Repo",
                repository_name=f"dbops/{service}",
                image_tag_mutability=ecr.TagMutability.IMMUTABLE,
                image_scan_on_push=True,
                lifecycle_rules=[
                    ecr.LifecycleRule(
                        description=f"keep the last {KEEP_IMAGES} images",
                        tag_status=ecr.TagStatus.ANY,
                        max_image_count=KEEP_IMAGES,
                    )
                ],
                removal_policy=cdk.RemovalPolicy.RETAIN,
            )
            for service in SERVICES
        }

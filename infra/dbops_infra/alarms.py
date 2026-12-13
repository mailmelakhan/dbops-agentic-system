"""Operational alarms on DB Ops itself (deployment design §5.5), all to the SNS topic ``dbops-ops-alerts``.

Names start ``dbopsapp-``: health-analytics' reconciler owns ``dbops-*`` alarms on the managed databases and must
never touch these. The load-balancer alarms exist once the load balancer forwards to the app (a certificate is set).
"""

from __future__ import annotations

import aws_cdk as cdk
from aws_cdk import aws_cloudwatch as cw
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_ecs as ecs
from aws_cdk import aws_elasticloadbalancingv2 as elbv2
from aws_cdk import aws_rds as rds
from aws_cdk import aws_sns as sns
from constructs import Construct

TOPIC_NAME = "dbops-ops-alerts"
PREFIX = "dbopsapp-"
RDS_CPU_PERCENT = 80
RDS_FREE_STORAGE_FRACTION = 0.2
ALB_5XX_PERCENT = 5
# Below this many requests in 5 minutes the 5xx percentage isn't computed: one failed request out of three at
# night shouldn't page anyone.
ALB_5XX_MIN_REQUESTS = 20
ONE_MINUTE = cdk.Duration.minutes(1)
FIVE_MINUTES = cdk.Duration.minutes(5)


def _camel(name: str) -> str:
    return name.title().replace("-", "")


class OpsAlarms(Construct):
    """Exposes ``topic`` and ``alarms`` (by name)."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        cluster: ecs.ICluster,
        services: dict[str, ecs.FargateService],
        db: rds.DatabaseInstance,
        allocated_storage_gib: int,
        load_balancer: elbv2.ApplicationLoadBalancer,
        frontend_target_group: elbv2.ApplicationTargetGroup | None,
    ) -> None:
        super().__init__(scope, construct_id)
        # Not KMS-encrypted: CloudWatch can't publish to a topic under the AWS-managed SNS key, and alarm
        # notifications carry no secrets.
        self.topic = sns.Topic(self, "Topic", topic_name=TOPIC_NAME, display_name="DB Ops operational alarms")
        self._action = cw_actions.SnsAction(self.topic)
        self.alarms: dict[str, cw.Alarm] = {}

        # ------------------------------------------------------------ ECS (Container Insights metrics)
        for name, service in services.items():
            def task_metric(metric_name: str, service_name: str = service.service_name) -> cw.Metric:
                return cw.Metric(
                    namespace="ECS/ContainerInsights",
                    metric_name=metric_name,
                    dimensions_map={"ClusterName": cluster.cluster_name, "ServiceName": service_name},
                    statistic="Average",
                    period=ONE_MINUTE,
                )

            self._alarm(
                f"{_camel(name)}RunningBelowDesired",
                f"{name}-running-below-desired",
                f"DB Ops {name}: fewer tasks running than desired for 5 minutes",
                metric=cw.MathExpression(
                    expression="desired - FILL(running, 0)",  # no RunningTaskCount datapoint at 0 tasks
                    using_metrics={"desired": task_metric("DesiredTaskCount"),
                                   "running": task_metric("RunningTaskCount")},
                    label=f"{name} tasks missing",
                    period=ONE_MINUTE,
                ),
                threshold=0,
                comparison=cw.ComparisonOperator.GREATER_THAN_THRESHOLD,
                periods=5,
            )

        # ------------------------------------------------------------ RDS
        self._alarm(
            "RdsCpu",
            "rds-cpu",
            f"DB Ops PostgreSQL: CPU above {RDS_CPU_PERCENT}% for 15 minutes",
            metric=db.metric_cpu_utilization(period=FIVE_MINUTES, statistic="Average"),
            threshold=RDS_CPU_PERCENT,
            comparison=cw.ComparisonOperator.GREATER_THAN_THRESHOLD,
            periods=3,
        )
        # 20% of the allocated size. Storage autoscaling grows the volume at 10% free, so this is an early warning;
        # after a grow the threshold stays at 20% of the original allocation.
        self._alarm(
            "RdsFreeStorage",
            "rds-free-storage",
            f"DB Ops PostgreSQL: free storage below {RDS_FREE_STORAGE_FRACTION:.0%} of {allocated_storage_gib} GiB",
            metric=db.metric_free_storage_space(period=FIVE_MINUTES, statistic="Minimum"),
            threshold=RDS_FREE_STORAGE_FRACTION * allocated_storage_gib * 1024**3,
            comparison=cw.ComparisonOperator.LESS_THAN_THRESHOLD,
            periods=2,
        )

        # ------------------------------------------------------------ load balancer (once it serves the app)
        if frontend_target_group is None:
            return
        self._alarm(
            "UnhealthyTargets",
            "unhealthy-targets",
            "DB Ops load balancer: a frontend target unhealthy for 3 minutes",
            metric=frontend_target_group.metrics.unhealthy_host_count(period=ONE_MINUTE, statistic="Maximum"),
            threshold=1,
            comparison=cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            periods=3,
        )
        lb = load_balancer.metrics
        # RequestCount leaves out requests rejected before a target was chosen (for example 503 with no healthy
        # target), so those load-balancer 5xx are added to the denominator.
        self._alarm(
            "Alb5xx",
            "alb-5xx",
            f"DB Ops load balancer: more than {ALB_5XX_PERCENT}% of requests answered 5xx over 5 minutes",
            metric=cw.MathExpression(
                expression=(
                    f"IF((FILL(r, 0) + FILL(e, 0)) >= {ALB_5XX_MIN_REQUESTS}, "
                    "100 * (FILL(e, 0) + FILL(t, 0)) / (FILL(r, 0) + FILL(e, 0)), 0)"
                ),
                using_metrics={
                    "r": lb.request_count(period=FIVE_MINUTES, statistic="Sum"),
                    "e": lb.http_code_elb(elbv2.HttpCodeElb.ELB_5XX_COUNT, period=FIVE_MINUTES, statistic="Sum"),
                    "t": lb.http_code_target(elbv2.HttpCodeTarget.TARGET_5XX_COUNT, period=FIVE_MINUTES,
                                             statistic="Sum"),
                },
                label="5xx percent",
                period=FIVE_MINUTES,
            ),
            threshold=ALB_5XX_PERCENT,
            comparison=cw.ComparisonOperator.GREATER_THAN_THRESHOLD,
            periods=1,
        )

    def _alarm(
        self,
        construct_id: str,
        suffix: str,
        description: str,
        *,
        metric: cw.IMetric,
        threshold: float,
        comparison: cw.ComparisonOperator,
        periods: int,
    ) -> cw.Alarm:
        alarm = cw.Alarm(
            self,
            construct_id,
            alarm_name=f"{PREFIX}{suffix}",
            alarm_description=description,
            metric=metric,
            threshold=threshold,
            comparison_operator=comparison,
            evaluation_periods=periods,
            datapoints_to_alarm=periods,
            treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
        )
        alarm.add_alarm_action(self._action)
        alarm.add_ok_action(self._action)
        self.alarms[f"{PREFIX}{suffix}"] = alarm
        return alarm

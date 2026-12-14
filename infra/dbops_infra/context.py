"""Every CDK context value the DB Ops app reads, parsed and validated in one place.

Values may come from cdk.json / cdk.context.json (real JSON types) or from ``cdk synth -c key=value`` (always
strings), so lists accept a JSON list or a comma-separated string, and booleans accept true/false strings.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any

import aws_cdk as cdk
from constructs import Construct

DEFAULT_LLM_MODEL = "deepseek/deepseek-chat"
DEFAULT_REGION = "us-east-2"
DEFAULT_DB_BACKUP_RETENTION_DAYS = 7  # RDS allows 1-35; AWS free-plan accounts allow less
FREE_PLAN_DB_BACKUP_RETENTION_DAYS = 1
DEFAULT_VPC_CIDR = "10.10.0.0/16"
# A /20 leaves room for the subnet layout in network.create_network (2 AZs of /24, /22 and /24).
MAX_VPC_PREFIX = 20

# Global Constraints keys, plus `account` (falling back to CDK_DEFAULT_ACCOUNT, which the CDK CLI sets from the caller's
# credentials), `region` (default DEFAULT_REGION) and `skipNetworkChecks` (read by main.py only).
CONTEXT_KEYS = (
    "account",
    "region",
    "createVpc",
    "vpcCidr",
    "vpcId",
    "publicSubnetIds",
    "appSubnetIds",
    "dbSubnetIds",
    "createVpcEndpoints",
    "imageTag",
    "certificateArn",
    "domainName",
    "hostedZoneId",
    "lbDnsName",
    "dbopsAwsRegions",
    "llmModel",
    "healthAlertsQueueUrls",
    "healthAlertsTopicArn",
    "wafRateBlock",
    "dbBackupRetentionDays",
    "freePlan",
    "serviceTaskDefinitionArns",
    "serviceDesiredCounts",
    "bootstrap",
)

# The four ECS services; serviceTaskDefinitionArns must name a revision for each (ruling R6).
SERVICE_NAMES = ("frontend", "agent-api", "executor", "health-analytics")

_ACCOUNT = re.compile(r"^\d{12}$")
_REGION = re.compile(r"^[a-z]{2}(-[a-z]+)+-\d$")
_VPC = re.compile(r"^vpc-[0-9a-f]+$")
_SUBNET = re.compile(r"^subnet-[0-9a-f]+$")
_ZONE = re.compile(r"^Z[A-Z0-9]+$")
_DOMAIN = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}$")
_IMAGE_TAG = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
_ACM_ARN = re.compile(
    r"^arn:aws[a-z-]*:acm:(?P<region>[a-z0-9-]+):(?P<account>\d{12}):certificate/[A-Za-z0-9-]+$"
)
_TASK_DEF_ARN = re.compile(
    r"^arn:aws[a-z-]*:ecs:(?P<region>[a-z0-9-]+):(?P<account>\d{12}):task-definition/(?P<family>[A-Za-z0-9_-]+):\d+$"
)
_SNS_ARN = re.compile(r"^arn:aws[a-z-]*:sns:[a-z0-9-]+:\d{12}:[A-Za-z0-9_-]+$")


@dataclass(frozen=True)
class DbOpsContext:
    account: str
    region: str
    # The existing VPC to import (createVpc=false), or None when DB Ops creates its own (subnet tuples then empty).
    vpc_id: str | None
    public_subnet_ids: tuple[str, ...]
    app_subnet_ids: tuple[str, ...]
    db_subnet_ids: tuple[str, ...]
    create_vpc_endpoints: bool = False
    create_vpc: bool = False
    vpc_cidr: str = DEFAULT_VPC_CIDR
    image_tag: str | None = None  # the commit SHA; DbOpsApp (Task 13) requires it, ECR/Data do not
    certificate_arn: str | None = None
    domain_name: str | None = None
    hosted_zone_id: str | None = None
    # The load balancer's own DNS name, for the self-signed step before the domain exists (deployment design §5.4):
    # the Cognito callback host when certificateArn is set and domainName is not.
    lb_dns_name: str | None = None
    dbops_aws_regions: tuple[str, ...] = ()
    llm_model: str = DEFAULT_LLM_MODEL
    health_alerts_queue_urls: dict[str, str] = field(default_factory=dict)
    health_alerts_topic_arn: str | None = None
    waf_rate_block: bool = False
    db_backup_retention_days: int = DEFAULT_DB_BACKUP_RETENTION_DAYS
    # An AWS free-plan account: DbOpsData uses only what that plan allows (data_stack.py).
    free_plan: bool = False
    # service -> the task-definition revision ARN it runs now (pins the service; see app_stack.py)
    service_task_definition_arns: dict[str, str] = field(default_factory=dict)
    # service -> the desired count it runs at now; with pins, the template keeps these (fix C1), so only
    # DeployServices changes counts. Without it, pinned services get the spec counts (a hand deploy).
    service_desired_counts: dict[str, int] = field(default_factory=dict)
    bootstrap: bool = False

    @property
    def env(self) -> cdk.Environment:
        return cdk.Environment(account=self.account, region=self.region)

    @property
    def public_host(self) -> str | None:
        """The host users sign in on, or None while the load balancer can't serve HTTPS yet (step 1).

        ``domainName`` wins (CDK then creates its own certificate); otherwise ``lbDnsName`` with ``certificateArn``
        (the self-signed step). Taken from context rather than the load balancer's attribute, so DbOpsAuth (which
        holds the callback URL) never references DbOpsApp, which already references DbOpsAuth.
        """
        if self.domain_name:
            return self.domain_name
        if self.certificate_arn:
            return self.lb_dns_name
        return None

    @property
    def health_alerts_queue_urls_env(self) -> str:
        """The value of HEALTH_ALERTS_QUEUE_URLS as health-analytics parses it: ``region=url,region=url``."""
        return ",".join(f"{region}={url}" for region, url in self.health_alerts_queue_urls.items())

    @classmethod
    def from_app(cls, app: Construct) -> DbOpsContext:
        def get(key: str) -> Any:
            value = app.node.try_get_context(key)
            if isinstance(value, str):
                value = value.strip()
                return value or None
            return value

        problems: list[str] = []

        def check(key: str, fn):
            try:
                return fn(key, get(key))
            except ValueError as exc:
                problems.append(str(exc))
                return None

        account = check("account", lambda k, v: _pattern(k, v or os.environ.get("CDK_DEFAULT_ACCOUNT"), _ACCOUNT,
                                                        "a 12-digit AWS account ID (or set CDK_DEFAULT_ACCOUNT)"))
        # The region does not follow the CLI profile (CDK_DEFAULT_REGION): DB Ops deploys to DEFAULT_REGION unless
        # `region` says otherwise, so a profile set to another region cannot quietly deploy there.
        region = check("region", lambda k, v: _pattern(k, v or DEFAULT_REGION, _REGION, "an AWS region such as us-east-2"))
        create_vpc = check("createVpc", lambda k, v: _bool(k, v, default=False))
        if create_vpc:
            # DB Ops builds the VPC (network.create_network): the existing-VPC keys would be silently ignored.
            for key in ("vpcId", "publicSubnetIds", "appSubnetIds", "dbSubnetIds"):
                if get(key) is not None:
                    problems.append(f"{key}: not used with createVpc=true (DB Ops creates the VPC and its subnets)")
            vpc_id, public, app_subnets, db = None, (), (), ()
            vpc_cidr = check("vpcCidr", _vpc_cidr)
        else:
            vpc_id = check("vpcId", lambda k, v: _pattern(k, v, _VPC, "a VPC ID such as vpc-0abc1234"))
            public = check("publicSubnetIds", lambda k, v: _subnets(k, v, required=True))
            app_subnets = check("appSubnetIds", lambda k, v: _subnets(k, v, required=True))
            db = check("dbSubnetIds", lambda k, v: _subnets(k, v, required=False))
            vpc_cidr = None
            if get("vpcCidr") is not None:
                problems.append("vpcCidr: only used with createVpc=true")
        create_endpoints = check("createVpcEndpoints", lambda k, v: _bool(k, v, default=False))
        image_tag = check("imageTag", lambda k, v: _pattern(k, v, _IMAGE_TAG, "a Docker image tag", required=False))
        certificate_arn = check("certificateArn", lambda k, v: _pattern(k, v, _ACM_ARN, "an ACM certificate ARN",
                                                                        required=False))
        domain_name = check("domainName", lambda k, v: _pattern(k, v, _DOMAIN, "a lower-case DNS name",
                                                                required=False))
        hosted_zone_id = check("hostedZoneId", lambda k, v: _pattern(k, v, _ZONE, "a Route 53 hosted zone ID",
                                                                     required=False))
        lb_dns_name = check("lbDnsName", lambda k, v: _pattern(k, v.lower() if isinstance(v, str) else v, _DOMAIN,
                                                               "the load balancer's DNS name (no scheme or path)",
                                                               required=False))
        regions = check("dbopsAwsRegions", _regions)
        llm_model = check("llmModel", lambda k, v: _string(k, v) or DEFAULT_LLM_MODEL)
        queue_urls = check("healthAlertsQueueUrls", _queue_urls)
        topic_arn = check("healthAlertsTopicArn", lambda k, v: _pattern(k, v, _SNS_ARN, "an SNS topic ARN",
                                                                        required=False))
        waf_rate_block = check("wafRateBlock", lambda k, v: _bool(k, v, default=False))
        free_plan = check("freePlan", lambda k, v: _bool(k, v, default=False))
        backup_days = check("dbBackupRetentionDays", _backup_retention_days)
        pins = check("serviceTaskDefinitionArns", _task_definition_pins)
        counts = check("serviceDesiredCounts", _desired_counts)
        if counts and get("serviceTaskDefinitionArns") is None:
            problems.append("serviceDesiredCounts: only meaningful with serviceTaskDefinitionArns (pinned services)")
        bootstrap = check("bootstrap", lambda k, v: _bool(k, v, default=False))
        if certificate_arn and not domain_name and get("lbDnsName") is None:
            problems.append("lbDnsName: missing; with certificateArn and no domainName, give the load balancer's DNS "
                            "name (the LoadBalancerDnsName output of DbOpsApp, printed by scripts/self-signed-cert.sh) "
                            "so Cognito can send users back to it")
        if certificate_arn and account and region:
            m = _ACM_ARN.match(certificate_arn)
            if (m["region"], m["account"]) != (region, account):
                problems.append(f"certificateArn: not in {account}/{region}: {certificate_arn}; the load balancer only "
                                "uses certificates from its own account and region (re-run scripts/self-signed-cert.sh "
                                "with credentials for that account)")
        if pins and account and region:
            for service, arn in pins.items():
                m = _TASK_DEF_ARN.match(arn)
                if (m["region"], m["account"]) != (region, account):
                    problems.append(f"serviceTaskDefinitionArns: {service}'s ARN is not in {account}/{region}: {arn}")

        if problems:
            raise ValueError("Bad or missing CDK context values:\n  - " + "\n  - ".join(problems))

        return cls(
            account=account,
            region=region,
            vpc_id=vpc_id,
            public_subnet_ids=public,
            app_subnet_ids=app_subnets,
            db_subnet_ids=db or app_subnets,
            create_vpc_endpoints=create_endpoints,
            create_vpc=bool(create_vpc),
            vpc_cidr=vpc_cidr or DEFAULT_VPC_CIDR,
            image_tag=image_tag,
            certificate_arn=certificate_arn,
            domain_name=domain_name,
            hosted_zone_id=hosted_zone_id,
            lb_dns_name=lb_dns_name,
            dbops_aws_regions=regions or (region,),
            llm_model=llm_model,
            health_alerts_queue_urls=queue_urls or {},
            health_alerts_topic_arn=topic_arn,
            waf_rate_block=waf_rate_block,
            db_backup_retention_days=backup_days
            or (FREE_PLAN_DB_BACKUP_RETENTION_DAYS if free_plan else DEFAULT_DB_BACKUP_RETENTION_DAYS),
            free_plan=bool(free_plan),
            service_task_definition_arns=pins or {},
            service_desired_counts=counts or {},
            bootstrap=bootstrap,
        )


def _vpc_cidr(key: str, value: Any) -> str:
    if value is None:
        return DEFAULT_VPC_CIDR
    try:
        net = ipaddress.IPv4Network(str(value), strict=True)
    except ValueError:
        raise ValueError(f"{key}: expected an IPv4 CIDR block such as {DEFAULT_VPC_CIDR}, got {value!r}") from None
    if "/" not in str(value) or not net.is_private:
        raise ValueError(f"{key}: expected a private IPv4 CIDR block such as {DEFAULT_VPC_CIDR}, got {value!r}")
    if net.prefixlen > MAX_VPC_PREFIX:
        raise ValueError(f"{key}: {value} is too small; use /{MAX_VPC_PREFIX} or larger (e.g. /16)")
    return str(net)


def _string(key: str, value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{key}: expected a string, got {value!r}")  # noqa: TRY004 - from_app's contract is ValueError naming the key
    return value


def _pattern(key: str, value: Any, pattern: re.Pattern, what: str, *, required: bool = True) -> str | None:
    if value is None:
        if required:
            raise ValueError(f"{key}: missing; expected {what}")
        return None
    if not isinstance(value, str) or not pattern.match(value):
        raise ValueError(f"{key}: {value!r} is not {what}")
    return value


def _list(key: str, value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",")]
    elif isinstance(value, (list, tuple)):
        items = [str(part).strip() for part in value]
    else:
        raise ValueError(f"{key}: expected a list or a comma-separated string, got {value!r}")  # noqa: TRY004 - from_app's contract is ValueError naming the key
    items = [i for i in items if i]
    if len(set(items)) != len(items):
        raise ValueError(f"{key}: duplicate entries in {items}")
    return tuple(items)


def _subnets(key: str, value: Any, *, required: bool) -> tuple[str, ...] | None:
    if value is None:
        if required:
            raise ValueError(f"{key}: missing; expected at least 2 subnet IDs in different availability zones")
        return None
    items = _list(key, value)
    if not items:
        raise ValueError(f"{key}: empty; expected at least 2 subnet IDs")
    bad = [i for i in items if not _SUBNET.match(i)]
    if bad:
        raise ValueError(f"{key}: not subnet IDs: {', '.join(bad)}")
    return items


def _backup_retention_days(key: str, value: Any) -> int | None:
    """1-35 days. Not 0: that turns off automated backups and point-in-time restore for DB Ops' own database."""
    if value is None:
        return None  # the default depends on freePlan
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 35:
        raise ValueError(f"{key}: expected a whole number of days from 1 to 35, got {value!r}")
    return value


def _bool(key: str, value: Any, *, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in ("true", "false"):
        return value.lower() == "true"
    raise ValueError(f"{key}: {value!r} is not true or false")


def _regions(key: str, value: Any) -> tuple[str, ...] | None:
    if value is None:
        return None
    items = _list(key, value)
    bad = [i for i in items if not _REGION.match(i)]
    if bad or not items:
        raise ValueError(f"{key}: not AWS regions: {', '.join(bad) or '(empty)'}")
    return items


def _queue_urls(key: str, value: Any) -> dict[str, str] | None:
    """``{"eu-west-1": "https://sqs..."}`` or the env form ``eu-west-1=https://sqs...,us-east-1=...``."""
    if value is None:
        return None
    if isinstance(value, str):
        pairs: dict[str, str] = {}
        for part in filter(None, (p.strip() for p in value.split(","))):
            region, sep, url = part.partition("=")
            if not sep:
                raise ValueError(f"{key}: malformed pair {part!r}, expected region=url")
            pairs[region.strip()] = url.strip()
        value = pairs
    if not isinstance(value, dict):
        raise ValueError(f"{key}: expected a region->queue URL mapping, got {value!r}")  # noqa: TRY004 - from_app's contract is ValueError naming the key
    for region, url in value.items():
        if not _REGION.match(str(region)) or not str(url).startswith("https://"):
            raise ValueError(f"{key}: bad entry {region}={url}")
    return {str(r): str(u) for r, u in value.items()}


def _task_definition_pins(key: str, value: Any) -> dict[str, str] | None:
    """``{"frontend": arn, "agent-api": arn, "executor": arn, "health-analytics": arn}``, or that map as a JSON
    string (``-c``). All four or none: a partial map would leave a service free to roll to the newest revision."""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            raise ValueError(f"{key}: not a JSON object: {value!r}") from None
    if not isinstance(value, dict):
        raise ValueError(f"{key}: expected a service -> task-definition ARN mapping, got {value!r}")  # noqa: TRY004 - from_app's contract is ValueError naming the key
    unknown = sorted(set(value) - set(SERVICE_NAMES))
    missing = [s for s in SERVICE_NAMES if s not in value]
    if unknown or missing:
        raise ValueError(f"{key}: needs exactly {', '.join(SERVICE_NAMES)}"
                         + (f"; missing {', '.join(missing)}" if missing else "")
                         + (f"; unknown {', '.join(unknown)}" if unknown else ""))
    for service, arn in value.items():
        m = _TASK_DEF_ARN.match(str(arn))
        if not m:
            raise ValueError(f"{key}: {service}: {arn!r} is not a task-definition revision ARN")
        if m["family"] != f"dbops-{service}":
            raise ValueError(f"{key}: {service}: {arn!r} is not a revision of family dbops-{service}")
    return {s: str(value[s]) for s in SERVICE_NAMES}


def _desired_counts(key: str, value: Any) -> dict[str, int] | None:
    """``{"frontend": 2, "agent-api": 1, "executor": 1, "health-analytics": 1}``, or that map as a JSON string."""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            raise ValueError(f"{key}: not a JSON object: {value!r}") from None
    if not isinstance(value, dict):
        raise ValueError(f"{key}: expected a service -> desired count mapping, got {value!r}")  # noqa: TRY004 - from_app's contract is ValueError naming the key
    unknown = sorted(set(value) - set(SERVICE_NAMES))
    missing = [s for s in SERVICE_NAMES if s not in value]
    if unknown or missing:
        raise ValueError(f"{key}: needs exactly {', '.join(SERVICE_NAMES)}"
                         + (f"; missing {', '.join(missing)}" if missing else "")
                         + (f"; unknown {', '.join(unknown)}" if unknown else ""))
    for service, count in value.items():
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError(f"{key}: {service}: {count!r} is not an integer >= 0")
    return {s: value[s] for s in SERVICE_NAMES}

"""Shared fakes for the CDK tests. No test calls AWS.

Lookup seam (documented choice): the production code always calls ``Vpc.from_lookup(vpc_id=...)``. The tests
pre-populate CDK's lookup cache by putting a fake VPC description under the exact ``vpc-provider:...`` context key
the lookup asks for, so the real lookup code path runs without the CDK CLI or AWS credentials.
"""

from __future__ import annotations

import json
from pathlib import Path

import aws_cdk as cdk

ACCOUNT = "111111111111"
REGION = "eu-west-1"
VPC_ID = "vpc-0abc1234"

PUBLIC = ["subnet-0a010000", "subnet-0a020000"]
APP = ["subnet-0b010000", "subnet-0b020000"]
DB = ["subnet-0c010000", "subnet-0c020000"]
AZS = ["eu-west-1a", "eu-west-1b"]

QUEUE_URL = f"https://sqs.{REGION}.amazonaws.com/{ACCOUNT}/dbops-health-alerts"
TOPIC_ARN = f"arn:aws:sns:{REGION}:{ACCOUNT}:dbops-health-alerts"

SERVICE_NAMES = ("frontend", "agent-api", "executor", "health-analytics")
# The revisions the services run now (context serviceTaskDefinitionArns); the default test path is the pinned one.
PINNED_ARNS = {n: f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/dbops-{n}:7" for n in SERVICE_NAMES}

VPC_LOOKUP_KEY = (
    f"vpc-provider:account={ACCOUNT}:filter.vpc-id={VPC_ID}:region={REGION}:returnAsymmetricSubnets=true"
)


def _group(name: str, kind: str, ids: list[str], octet: int) -> dict:
    return {
        "name": name,
        "type": kind,
        "subnets": [
            {
                "subnetId": sid,
                "cidr": f"10.0.{octet + i}.0/24",
                "availabilityZone": AZS[i],
                "routeTableId": f"rtb-{sid.removeprefix('subnet-')}",
            }
            for i, sid in enumerate(ids)
        ],
    }


FAKE_VPC = {
    "vpcId": VPC_ID,
    "vpcCidrBlock": "10.0.0.0/16",
    "ownerAccountId": ACCOUNT,
    "availabilityZones": [],
    "subnetGroups": [
        _group("Public", "Public", PUBLIC, 0),
        _group("Private", "Private", APP, 10),
        _group("Isolated", "Isolated", DB, 20),
    ],
}


# The feature flags from cdk.json, so tests synthesize exactly what `cdk synth` would.
FEATURE_FLAGS = json.loads((Path(__file__).parents[1] / "cdk.json").read_text())["context"]


def base_context(**overrides) -> dict:
    ctx = {
        **FEATURE_FLAGS,
        "account": ACCOUNT,
        "region": REGION,
        "vpcId": VPC_ID,
        "publicSubnetIds": list(PUBLIC),
        "appSubnetIds": list(APP),
        "dbSubnetIds": list(DB),
        "imageTag": "abc123",
        "healthAlertsQueueUrls": {REGION: QUEUE_URL},
        "healthAlertsTopicArn": TOPIC_ARN,
        "serviceTaskDefinitionArns": dict(PINNED_ARNS),
        VPC_LOOKUP_KEY: FAKE_VPC,
    }
    for key, value in overrides.items():
        if value is None:
            ctx.pop(key, None)
        else:
            ctx[key] = value
    return ctx


def make_app(**overrides) -> cdk.App:
    return cdk.App(context=base_context(**overrides))


# createVpc=true: no VPC or subnet keys, and the AZ lookup CDK makes for a new VPC, cached the way the CLI caches it.
AZ_LOOKUP_KEY = f"availability-zones:account={ACCOUNT}:region={REGION}"
NEW_VPC_OVERRIDES = {
    "createVpc": True,
    "vpcId": None,
    "publicSubnetIds": None,
    "appSubnetIds": None,
    "dbSubnetIds": None,
    VPC_LOOKUP_KEY: None,
    AZ_LOOKUP_KEY: [*AZS, "eu-west-1c"],
}


def make_new_vpc_app(**overrides) -> cdk.App:
    return make_app(**{**NEW_VPC_OVERRIDES, **overrides})


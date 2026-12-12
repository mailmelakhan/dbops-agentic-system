"""health-analytics' IAM policy (spec 13, R4): reads, plus writes only on `dbops-*` alarms, its queue and its topic.

CODE_CALLS is every AWS call the service makes (health_analytics/*.py and the dbops_core scope resolver it uses).
`test_code_calls_are_the_fixed_list` scans that source for boto3 operation names, so a new call fails here until
the policy (and this list) are updated.
"""

import json
import re
from fnmatch import fnmatchcase
from pathlib import Path

import botocore.session
from botocore import xform_name

SERVICE = Path(__file__).resolve().parents[1]
REPO = SERVICE.parents[1]
POLICY = SERVICE / "iam-policy.json"
SOURCES = [*sorted((SERVICE / "src" / "health_analytics").glob("*.py")),
           REPO / "libs" / "dbops_core" / "src" / "dbops_core" / "scope.py"]

ALARMS = "arn:aws:cloudwatch:*:*:alarm:dbops-*"
QUEUE = "arn:aws:sqs:*:*:dbops-health-alerts"
TOPIC_PLACEHOLDER = "arn:aws:sns:HOME_REGION:ACCOUNT_ID:dbops-health-alerts"
WRITE_PREFIXES = ("Put", "Delete", "Tag", "Untag", "Create", "Modify", "Set", "Add", "Remove", "Start", "Stop")
WRITES = {"sqs:DeleteMessage", "sqs:ChangeMessageVisibility", "sns:Publish"}

# IAM action -> boto3 method. Every AWS call in the code, and nothing else (R4: no Put/DeleteAnomalyDetector).
CODE_CALLS = {
    "rds:DescribeDBInstances": "describe_db_instances",  # scope resolver, aws.AwsReader
    "rds:DescribeDBClusters": "describe_db_clusters",
    "rds:DescribeDBParameters": "describe_db_parameters",  # max_connections
    "rds:DescribePendingMaintenanceActions": "describe_pending_maintenance_actions",
    "cloudwatch:GetMetricData": "get_metric_data",
    "cloudwatch:DescribeAlarms": "describe_alarms",
    "cloudwatch:PutMetricAlarm": "put_metric_alarm",  # with Tags: also authorizes TagResource
    "cloudwatch:TagResource": "tag_resource",
    "cloudwatch:ListTagsForResource": "list_tags_for_resource",
    "cloudwatch:DeleteAlarms": "delete_alarms",
    "pi:GetResourceMetrics": "get_resource_metrics",
    "pi:DescribeDimensionKeys": "describe_dimension_keys",
    "pi:ListAvailableResourceMetrics": "list_available_resource_metrics",  # counter availability, once a day
    "sqs:ReceiveMessage": "receive_message",
    "sqs:DeleteMessage": "delete_message",
    "sns:Publish": "publish",
}


def _list(v):
    return v if isinstance(v, list) else [v]


def statements():
    doc = json.loads(POLICY.read_text())
    assert doc["Version"] == "2012-10-17"
    return doc["Statement"]


def actions():
    return {a for s in statements() for a in _list(s["Action"])}


def is_write(action: str) -> bool:
    return action in WRITES or action.split(":", 1)[1].startswith(WRITE_PREFIXES)


def test_policy_is_allow_only_with_unique_sids():
    sids = [s["Sid"] for s in statements()]
    assert all(sids) and len(sids) == len(set(sids))
    assert all(s["Effect"] == "Allow" and "NotAction" not in s and "NotResource" not in s for s in statements())


def test_no_wildcard_actions():
    for a in actions():
        assert "*" not in a, a


def test_actions_are_exactly_the_calls_the_code_makes():
    assert actions() == set(CODE_CALLS)


def test_no_anomaly_detector_actions():
    """R4: anomaly alarms are created by PutMetricAlarm alone; detectors can't be scoped to dbops-*."""
    assert not {a for a in actions() if "AnomalyDetector" in a}


def test_rds_is_describe_only():
    for a in actions():
        if a.startswith("rds:"):
            assert fnmatchcase(a, "rds:Describe*") or a == "rds:ListTagsForResource", a


def test_every_write_reaches_only_dbops_alarms_the_queue_or_the_topic():
    writes = set()
    for s in statements():
        stmt_writes = [a for a in _list(s["Action"]) if is_write(a)]
        if not stmt_writes:
            continue
        writes |= set(stmt_writes)
        for r in _list(s["Resource"]):
            if any(a.startswith("cloudwatch:") for a in stmt_writes):
                assert r == ALARMS, (s["Sid"], r)
            elif any(a.startswith("sqs:") for a in stmt_writes):
                assert r == QUEUE, (s["Sid"], r)
            else:
                assert stmt_writes == ["sns:Publish"] and r == TOPIC_PLACEHOLDER, (s["Sid"], r)
    assert writes == {"cloudwatch:PutMetricAlarm", "cloudwatch:TagResource", "cloudwatch:DeleteAlarms",
                      "sqs:DeleteMessage", "sns:Publish"}


def test_queue_statement_never_reaches_the_dead_letter_queue():
    for s in statements():
        for r in _list(s["Resource"]):
            assert "dlq" not in r, (s["Sid"], r)


def test_reads_with_resource_scoping_are_scoped():
    by_action = {a: _list(s["Resource"]) for s in statements() for a in _list(s["Action"])}
    assert by_action["pi:GetResourceMetrics"] == by_action["pi:DescribeDimensionKeys"] == by_action[
        "pi:ListAvailableResourceMetrics"] == ["arn:aws:pi:*:*:metrics/rds/*"]
    assert by_action["cloudwatch:ListTagsForResource"] == [ALARMS]
    assert by_action["sqs:ReceiveMessage"] == [QUEUE]


def test_pi_actions_are_exactly_three():
    """Global constraint: no pi:GetDimensionKeyDetails (it returns untokenized db.sql), nothing else."""
    assert {a for a in actions() if a.startswith("pi:")} == {
        "pi:GetResourceMetrics", "pi:DescribeDimensionKeys", "pi:ListAvailableResourceMetrics"}


def _operations() -> dict[str, set[str]]:
    """boto3 method name -> services that have it, for the five services health-analytics uses."""
    session = botocore.session.get_session()
    ops: dict[str, set[str]] = {}
    for service in ("rds", "cloudwatch", "pi", "sqs", "sns"):
        for op in session.get_service_model(service).operation_names:
            ops.setdefault(xform_name(op), set()).add(service)
    return ops


def test_code_calls_are_the_fixed_list():
    """Every boto3 operation named in the code (`.op`, called or passed to a pager, or `"op"` for get_paginator and
    getattr) is in CODE_CALLS."""
    text = "\n".join(p.read_text() for p in SOURCES)
    ops = _operations()
    found = {op for op in ops if re.search(rf"\.{op}\b|[\"']{op}[\"']", text)}
    assert found == set(CODE_CALLS.values())
    for action, method in CODE_CALLS.items():
        assert action.split(":")[0] in ops[method], action

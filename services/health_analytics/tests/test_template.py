"""infra/health-alerts.yaml (spec 5): CloudWatch `dbops-*` alarm state changes -> EventBridge -> SQS, DLQ, and an
optional SNS topic. Long-form intrinsics only, so plain yaml.safe_load reads it."""

from pathlib import Path

import pytest
import yaml

TEMPLATE = Path(__file__).resolve().parents[3] / "infra" / "health-alerts.yaml"


@pytest.fixture(scope="module")
def tpl():
    return yaml.safe_load(TEMPLATE.read_text())


def of_type(tpl, rtype):
    return {k: r for k, r in tpl["Resources"].items() if r["Type"] == rtype}


def one(tpl, rtype):
    (item,) = of_type(tpl, rtype).items()
    return item


def queues(tpl):
    by_name = {r["Properties"]["QueueName"]: (k, r) for k, r in of_type(tpl, "AWS::SQS::Queue").items()}
    assert set(by_name) == {"dbops-health-alerts", "dbops-health-alerts-dlq"}
    return by_name["dbops-health-alerts"], by_name["dbops-health-alerts-dlq"]


def test_parameters(tpl):
    p = tpl["Parameters"]
    assert p["CreateTopic"]["AllowedValues"] == ["true", "false"] and p["CreateTopic"]["Default"] == "false"
    assert p["TopicName"]["Default"] == "dbops-health-alerts"


def test_rule_pattern_prefix_and_states(tpl):
    _, rule = one(tpl, "AWS::Events::Rule")
    pattern = rule["Properties"]["EventPattern"]
    assert pattern == {
        "source": ["aws.cloudwatch"],
        "detail-type": ["CloudWatch Alarm State Change"],
        "detail": {"alarmName": [{"prefix": "dbops-"}], "state": {"value": ["ALARM", "OK"]}},
    }
    assert rule["Properties"]["State"] == "ENABLED"


def test_rule_targets_queue_with_dead_letter(tpl):
    (q_key, _), (dlq_key, _) = queues(tpl)
    _, rule = one(tpl, "AWS::Events::Rule")
    (target,) = rule["Properties"]["Targets"]
    assert target["Arn"] == {"Fn::GetAtt": [q_key, "Arn"]}
    assert target["DeadLetterConfig"] == {"Arn": {"Fn::GetAtt": [dlq_key, "Arn"]}}


def test_queue_redrive_and_dlq_retention(tpl):
    (_, q), (dlq_key, dlq) = queues(tpl)
    assert q["Properties"]["RedrivePolicy"] == {"deadLetterTargetArn": {"Fn::GetAtt": [dlq_key, "Arn"]},
                                                "maxReceiveCount": 5}
    assert dlq["Properties"]["MessageRetentionPeriod"] == 14 * 24 * 3600


def test_queue_policies_allow_only_the_rule(tpl):
    rule_key, _ = one(tpl, "AWS::Events::Rule")
    covered = set()
    for pol in of_type(tpl, "AWS::SQS::QueuePolicy").values():
        for stmt in pol["Properties"]["PolicyDocument"]["Statement"]:
            assert stmt["Effect"] == "Allow"
            assert stmt["Principal"] == {"Service": "events.amazonaws.com"}
            assert stmt["Action"] == "sqs:SendMessage"
            assert stmt["Condition"] == {"ArnEquals": {"aws:SourceArn": {"Fn::GetAtt": [rule_key, "Arn"]}}}
        covered |= {q["Ref"] for q in pol["Properties"]["Queues"]}
    (q_key, _), (dlq_key, _) = queues(tpl)
    assert covered == {q_key, dlq_key}  # the DLQ too: EventBridge writes undeliverable events there


def test_topic_is_conditional_on_create_topic(tpl):
    topic_key, topic = one(tpl, "AWS::SNS::Topic")
    cond = topic["Condition"]
    assert tpl["Conditions"][cond] == {"Fn::Equals": [{"Ref": "CreateTopic"}, "true"]}
    assert topic["Properties"]["TopicName"] == {"Ref": "TopicName"}
    out = tpl["Outputs"]
    assert out["TopicArn"]["Condition"] == cond and out["TopicArn"]["Value"] == {"Ref": topic_key}
    (q_key, _), _ = queues(tpl)
    assert out["QueueUrl"]["Value"] == {"Ref": q_key} and "Condition" not in out["QueueUrl"]


def test_only_these_resource_types(tpl):
    assert {r["Type"] for r in tpl["Resources"].values()} == {
        "AWS::SQS::Queue", "AWS::SQS::QueuePolicy", "AWS::Events::Rule", "AWS::SNS::Topic"}

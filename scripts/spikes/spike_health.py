"""Throwaway real-AWS spikes for health-analytics (spec section 15).

Reuses the RDS resources from spike_rds.py (one Postgres instance, one Aurora cluster) and adds
Performance Insights on the Postgres instance. Everything is tagged dbops:spike=true or named
dbops-spike-*. Never touches anything else.

    uv run python scripts/spikes/spike_health.py up | anomaly | events | pi | params
                                                 | aurora-metrics | down
"""
import json
import sys
import time

import spike_rds as base
from botocore.exceptions import ClientError
from spike_rds import AURORA, AURORA_MEMBER, PG, REGION, SESSION, log

cw = SESSION.client("cloudwatch", region_name=REGION)
events_c = SESSION.client("events", region_name=REGION)
sqs = SESSION.client("sqs", region_name=REGION)
sns = SESSION.client("sns", region_name=REGION)
pi = SESSION.client("pi", region_name=REGION)
iam = SESSION.client("iam", region_name=REGION)
rds = base.rds

PREFIX = "dbops-spike-"
ANOMALY = PREFIX + "anomaly"
EVT_ALARM = PREFIX + "events"
RULE = PREFIX + "alarm-rule"
QUEUE = PREFIX + "alerts"
TOPIC = PREFIX + "topic"
CW_TAGS = [{"Key": "dbops:spike", "Value": "true"}]


def dump(x):
    print(json.dumps(x, indent=1, default=str))


def up():
    base.up()
    i = base.get_instance(PG)
    if not i.get("PerformanceInsightsEnabled"):
        rds.modify_db_instance(DBInstanceIdentifier=PG, EnablePerformanceInsights=True,
                               PerformanceInsightsRetentionPeriod=7, ApplyImmediately=True)
        log("enabling PI on", PG)
    ok = base.wait(lambda: base.get_instance(PG),
                   lambda r: r and r["DBInstanceStatus"] == "available" and r.get("PerformanceInsightsEnabled"),
                   PG + " PI")
    if not ok:
        log("PI not yet enabled; re-run `up`")
        sys.exit(2)
    print("pg DbiResourceId:", i["DbiResourceId"])
    print("health spike resources ready")


def anomaly():
    dims = [{"Name": "DBInstanceIdentifier", "Value": PG}]
    metrics = [
        {"Id": "m1", "ReturnData": True, "MetricStat": {
            "Metric": {"Namespace": "AWS/RDS", "MetricName": "CPUUtilization", "Dimensions": dims},
            "Period": 60, "Stat": "Average"}},
        {"Id": "ad1", "Expression": "ANOMALY_DETECTION_BAND(m1, 3)", "Label": "band", "ReturnData": True},
    ]
    try:
        cw.put_metric_alarm(
            AlarmName=ANOMALY, Metrics=metrics, ThresholdMetricId="ad1",
            ComparisonOperator="GreaterThanUpperThreshold", EvaluationPeriods=3, DatapointsToAlarm=3,
            TreatMissingData="notBreaching", Tags=CW_TAGS)
        print("RESULT: PutMetricAlarm succeeded WITHOUT PutAnomalyDetector")
    except ClientError as e:
        print("RESULT: PutMetricAlarm FAILED:", e)
    a = cw.describe_alarms(AlarmNames=[ANOMALY])
    print("alarm exists:", bool(a["MetricAlarms"]), "state:", [x["StateValue"] for x in a["MetricAlarms"]])
    dump([{k: x.get(k) for k in ("ThresholdMetricId", "ComparisonOperator")} for x in a["MetricAlarms"]])
    det = cw.describe_anomaly_detectors(Namespace="AWS/RDS", MetricName="CPUUtilization",
                                        Dimensions=dims)["AnomalyDetectors"]
    print("anomaly detectors now existing for the metric (auto-created?):", len(det))
    dump(det)
    acct = SESSION.client("sts").get_caller_identity()["Account"]
    alarm_arn = f"arn:aws:cloudwatch:{REGION}:{acct}:alarm:{ANOMALY}"
    policy = {"Version": "2012-10-17", "Statement": [{
        "Effect": "Allow", "Action": ["cloudwatch:PutMetricAlarm", "cloudwatch:TagResource"],
        "Resource": f"arn:aws:cloudwatch:{REGION}:{acct}:alarm:dbops-*"}]}
    for act, res in (("cloudwatch:PutMetricAlarm", alarm_arn), ("cloudwatch:TagResource", alarm_arn),
                     ("cloudwatch:PutAnomalyDetector", "*"), ("cloudwatch:DeleteAnomalyDetector", "*")):
        r = iam.simulate_custom_policy(PolicyInputList=[json.dumps(policy)], ActionNames=[act],
                                       ResourceArns=[res])["EvaluationResults"][0]
        print("simulate (policy = PutMetricAlarm+TagResource on alarm:dbops-* only)", act, "->", r["EvalDecision"])


def events():
    acct = SESSION.client("sts").get_caller_identity()["Account"]
    qurl = sqs.create_queue(QueueName=QUEUE, tags={"dbops:spike": "true"})["QueueUrl"]
    qarn = sqs.get_queue_attributes(QueueUrl=qurl, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    rule_arn = f"arn:aws:events:{REGION}:{acct}:rule/{RULE}"
    sqs.set_queue_attributes(QueueUrl=qurl, Attributes={"Policy": json.dumps({
        "Version": "2012-10-17", "Statement": [{
            "Effect": "Allow", "Principal": {"Service": "events.amazonaws.com"},
            "Action": "sqs:SendMessage", "Resource": qarn,
            "Condition": {"ArnEquals": {"aws:SourceArn": rule_arn}}}]})})
    pattern = {"source": ["aws.cloudwatch"], "detail-type": ["CloudWatch Alarm State Change"],
               "detail": {"alarmName": [{"prefix": PREFIX}]}}
    events_c.put_rule(Name=RULE, EventPattern=json.dumps(pattern), State="ENABLED", Tags=CW_TAGS)
    events_c.put_targets(Rule=RULE, Targets=[{"Id": "q", "Arn": qarn}])
    cw.put_metric_alarm(
        AlarmName=EVT_ALARM, Namespace="AWS/RDS", MetricName="CPUUtilization", Statistic="Average",
        Dimensions=[{"Name": "DBInstanceIdentifier", "Value": PG}], Period=60, EvaluationPeriods=1,
        Threshold=99, ComparisonOperator="GreaterThanThreshold", TreatMissingData="notBreaching",
        Tags=CW_TAGS)
    log("rule/queue/alarm ready; sleeping 15s for propagation")
    time.sleep(15)
    for state in ("ALARM", "OK"):
        cw.set_alarm_state(AlarmName=EVT_ALARM, StateValue=state, StateReason=f"spike {state}")
        log("set", state)
        time.sleep(3)
    got = []
    end = time.time() + 120
    while len(got) < 2 and time.time() < end:
        for m in sqs.receive_message(QueueUrl=qurl, MaxNumberOfMessages=10, WaitTimeSeconds=10,
                                     MessageAttributeNames=["All"]).get("Messages", []):
            got.append(m)
            print("=== raw SQS message", len(got), "MessageId", m["MessageId"])
            print(m["Body"])
            sqs.delete_message(QueueUrl=qurl, ReceiptHandle=m["ReceiptHandle"])
    print("messages received:", len(got))


def pi_check():
    pg = base.get_instance(PG)
    member = base.get_instance(AURORA_MEMBER)
    print("PG PerformanceInsightsEnabled:", pg.get("PerformanceInsightsEnabled"), "DbiResourceId", pg["DbiResourceId"])
    print("Aurora member PerformanceInsightsEnabled:", member.get("PerformanceInsightsEnabled"),
          "DbiResourceId", member["DbiResourceId"])
    end = time.time()
    start = end - 3600
    for label, inst in (("PI-enabled postgres", pg), ("PI-disabled aurora member", member)):
        rid = inst["DbiResourceId"]
        print(f"##### {label}: Identifier={rid}")
        calls = (
            ("describe_dimension_keys", pi.describe_dimension_keys, {
                "ServiceType": "RDS", "Identifier": rid, "StartTime": start, "EndTime": end,
                "Metric": "db.load.avg", "GroupBy": {"Group": "db.sql_tokenized", "Limit": 5},
                "PeriodInSeconds": 3600}),
            ("get_resource_metrics", pi.get_resource_metrics, {
                "ServiceType": "RDS", "Identifier": rid, "StartTime": start, "EndTime": end, "PeriodInSeconds": 60,
                "MetricQueries": [{"Metric": "db.load.avg"}]}),
        )
        for name, fn, kw in calls:
            try:
                print("--", name)
                dump(fn(**kw))
            except ClientError as e:
                print("ERROR", name, e.response["Error"]["Code"], e.response["Error"]["Message"])
    # also: does the instance identifier (not resource id) work?
    try:
        pi.get_resource_metrics(ServiceType="RDS", Identifier=PG, StartTime=start, EndTime=end,
                                PeriodInSeconds=60, MetricQueries=[{"Metric": "db.load.avg"}])
        print("identifier by DBInstanceIdentifier: WORKS")
    except ClientError as e:
        print("identifier by DBInstanceIdentifier ->", e.response["Error"]["Code"], e.response["Error"]["Message"])


def max_conn(fn, **kw):
    out = []
    for page in fn(**kw):
        out += [p for p in page["Parameters"] if p["ParameterName"] == "max_connections"]
    return out


def params():
    for inst in (PG, AURORA_MEMBER):
        i = base.get_instance(inst)
        for g in i["DBParameterGroups"]:
            n = g["DBParameterGroupName"]
            r = max_conn(rds.get_paginator("describe_db_parameters").paginate, DBParameterGroupName=n)
            print(f"instance {inst} group {n} engine {i['Engine']} class {i['DBInstanceClass']} "
                  f"status {g['ParameterApplyStatus']}")
            dump(r)
    c = base.get_cluster(AURORA)
    n = c["DBClusterParameterGroup"]
    r = max_conn(rds.get_paginator("describe_db_cluster_parameters").paginate, DBClusterParameterGroupName=n)
    print(f"cluster {AURORA} cluster-group {n}: max_connections entries in cluster params:", len(r))
    dump(r)
    print("raw ParameterValue strings:")
    for inst in (PG, AURORA_MEMBER):
        n = base.get_instance(inst)["DBParameterGroups"][0]["DBParameterGroupName"]
        for p in max_conn(rds.get_paginator("describe_db_parameters").paginate, DBParameterGroupName=n):
            print(" ", inst, repr(p.get("ParameterValue")), "source", p.get("Source"),
                  "apply", p.get("ApplyType"), "dyn", p.get("IsModifiable"))


def aurora_metrics():
    for name in ("FreeLocalStorage", "CommitLatency", "VolumeBytesUsed", "FreeStorageSpace"):
        seen = set()
        for page in cw.get_paginator("list_metrics").paginate(Namespace="AWS/RDS", MetricName=name):
            for m in page["Metrics"]:
                vals = [d["Value"] for d in m["Dimensions"]]
                if any(v.startswith(PREFIX) for v in vals):
                    seen.add(tuple((d["Name"], d["Value"]) for d in m["Dimensions"]))
        print(f"{name}: {sorted(seen) if seen else 'NOT PRESENT for spike resources'}")


def down():
    for a in cw.describe_alarms(AlarmNamePrefix=PREFIX)["MetricAlarms"]:
        cw.delete_alarms(AlarmNames=[a["AlarmName"]])
        log("deleted alarm", a["AlarmName"])
    try:
        events_c.remove_targets(Rule=RULE, Ids=["q"])
        events_c.delete_rule(Name=RULE)
        log("deleted rule", RULE)
    except ClientError as e:
        log("rule:", e.response["Error"]["Code"])
    for u in sqs.list_queues(QueueNamePrefix=PREFIX).get("QueueUrls", []):
        sqs.delete_queue(QueueUrl=u)
        log("deleted queue", u)
    for t in sns.list_topics()["Topics"]:
        if t["TopicArn"].endswith(":" + TOPIC):
            sns.delete_topic(TopicArn=t["TopicArn"])
            log("deleted topic", t["TopicArn"])
    for d in cw.describe_anomaly_detectors(Namespace="AWS/RDS", MetricName="CPUUtilization")["AnomalyDetectors"]:
        vals = [x["Value"] for x in d.get("Dimensions", [])]
        if any(v.startswith(PREFIX) for v in vals):
            cw.delete_anomaly_detector(SingleMetricAnomalyDetector={
                "Namespace": d["Namespace"], "MetricName": d["MetricName"],
                "Dimensions": d["Dimensions"], "Stat": d["Stat"]})
            log("deleted anomaly detector", vals)
    base.down()
    left = []
    left += [a["AlarmName"] for a in cw.describe_alarms(AlarmNamePrefix=PREFIX)["MetricAlarms"]]
    left += [r["Name"] for r in events_c.list_rules(NamePrefix=PREFIX)["Rules"]]
    left += sqs.list_queues(QueueNamePrefix=PREFIX).get("QueueUrls", [])
    left += [t["TopicArn"] for t in sns.list_topics()["Topics"] if t["TopicArn"].endswith(":" + TOPIC)]
    left += base.leftovers()
    print("nothing left" if not left else f"REMAINING: {left}")


CMDS = {"up": up, "anomaly": anomaly, "events": events, "pi": pi_check, "params": params,
        "aurora-metrics": aurora_metrics, "down": down}

if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in CMDS:
        sys.exit(__doc__)
    CMDS[sys.argv[1]]()

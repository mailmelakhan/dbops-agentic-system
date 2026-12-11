"""In-memory CloudWatch, Performance Insights, SQS and SNS doubles for health-analytics tests.

Response shapes follow the real AWS responses recorded in the health-analytics spec (section 15). Like
``FakeRds``: ``calls`` records ``(op, kwargs)`` and ``fail_next(op, code)`` makes the next call of ``op`` raise a
botocore ``ClientError``.
"""

import uuid
from datetime import UTC, datetime, timedelta

from botocore.exceptions import ClientError

from dbops_core_testing.fakes_rds import ACCOUNT, _pascal


def _error(op: str, code: str, message: str | None = None) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message or f"{code} (fake)"}}, _pascal(op))


class _Failing:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self._fail: dict[str, list[str]] = {}

    def fail_next(self, op: str, code: str) -> None:
        self._fail.setdefault(op, []).append(code)

    def _enter(self, op: str, kwargs: dict) -> None:
        self.calls.append((op, dict(kwargs)))
        queue = self._fail.get(op)
        if queue:
            raise _error(op, queue.pop(0))


class FakeCloudWatch(_Failing):
    MAX_QUERIES = 500

    def __init__(self, region: str = "us-east-1", page_size: int = 500):
        super().__init__()
        self.region = region
        self.page_size = page_size
        self.series: dict[tuple, list[tuple[datetime, float]]] = {}
        self.alarms: dict[str, dict] = {}
        self.tags: dict[str, list[dict]] = {}
        self.anomaly_detectors: list[dict] = []

    # metrics ----------------------------------------------------------------------------------
    def put_series(self, namespace: str, metric: str, dimensions: dict, points: list[tuple[datetime, float]]) -> None:
        key = (namespace, metric, tuple(sorted(dimensions.items())))
        self.series.setdefault(key, []).extend(points)

    def get_metric_data(self, **kw) -> dict:
        self._enter("get_metric_data", kw)
        queries = kw["MetricDataQueries"]
        assert len(queries) <= self.MAX_QUERIES, f"GetMetricData allows {self.MAX_QUERIES} queries, got {len(queries)}"
        flat: list[tuple[str, datetime, float]] = []
        for q in queries:
            for ts, value in self._query(q, kw["StartTime"], kw["EndTime"]):
                flat.append((q["Id"], ts, value))
        start = int(kw.get("NextToken") or 0)
        window = flat[start:start + self.page_size]
        results = {q["Id"]: {"Id": q["Id"], "Label": q["Id"], "Timestamps": [], "Values": [], "StatusCode": "Complete"}
                   for q in queries}
        for qid, ts, value in window:
            results[qid]["Timestamps"].append(ts)
            results[qid]["Values"].append(value)
        out: dict = {"MetricDataResults": list(results.values())}
        if start + self.page_size < len(flat):
            out["NextToken"] = str(start + self.page_size)
        return out

    def _query(self, q: dict, start: datetime, end: datetime) -> list[tuple[datetime, float]]:
        stat = q.get("MetricStat")
        if not stat:  # expressions are not modelled
            return []
        metric = stat["Metric"]
        dims = tuple(sorted((d["Name"], d["Value"]) for d in metric.get("Dimensions", [])))
        period, how = stat["Period"], stat["Stat"]
        buckets: dict[int, list[float]] = {}
        for ts, value in self.series.get((metric["Namespace"], metric["MetricName"], dims), []):
            if start <= ts < end:
                buckets.setdefault(int(ts.timestamp()) // period * period, []).append(value)
        agg = {"Average": lambda v: sum(v) / len(v), "Maximum": max, "Minimum": min, "Sum": sum}[how]
        return [(datetime.fromtimestamp(b, UTC), agg(v)) for b, v in sorted(buckets.items(), reverse=True)]

    # alarms -----------------------------------------------------------------------------------
    def put_metric_alarm(self, **kw) -> dict:
        self._enter("put_metric_alarm", kw)
        name = kw["AlarmName"]
        old = self.alarms.get(name, {})
        arn = f"arn:aws:cloudwatch:{self.region}:{ACCOUNT}:alarm:{name}"
        self.alarms[name] = {**kw, "AlarmArn": arn, "StateValue": old.get("StateValue", "INSUFFICIENT_DATA"),
                             "StateReason": old.get("StateReason", "Unchecked: Initial alarm creation")}
        if kw.get("Tags"):
            self.tags[arn] = list(kw["Tags"])
        return {}

    def delete_alarms(self, **kw) -> dict:
        self._enter("delete_alarms", kw)
        for name in kw["AlarmNames"]:
            alarm = self.alarms.pop(name, None)
            if alarm:
                self.tags.pop(alarm["AlarmArn"], None)
        return {}

    def describe_alarms(self, **kw) -> dict:
        self._enter("describe_alarms", kw)
        prefix = kw.get("AlarmNamePrefix", "")
        items = [dict(a) for n, a in sorted(self.alarms.items()) if n.startswith(prefix)]
        start = int(kw.get("NextToken") or 0)
        out: dict = {"MetricAlarms": items[start:start + self.page_size]}
        if start + self.page_size < len(items):
            out["NextToken"] = str(start + self.page_size)
        return out

    def tag_resource(self, **kw) -> dict:
        self._enter("tag_resource", kw)
        current = {t["Key"]: t["Value"] for t in self.tags.get(kw["ResourceARN"], [])}
        current.update({t["Key"]: t["Value"] for t in kw["Tags"]})
        self.tags[kw["ResourceARN"]] = [{"Key": k, "Value": v} for k, v in current.items()]
        return {}

    def list_tags_for_resource(self, **kw) -> dict:
        self._enter("list_tags_for_resource", kw)
        return {"Tags": list(self.tags.get(kw["ResourceARN"], []))}

    def set_alarm_state(self, **kw) -> dict:
        self._enter("set_alarm_state", kw)
        alarm = self.alarms.get(kw["AlarmName"])
        if alarm is None:
            raise _error("set_alarm_state", "ResourceNotFound", f"Alarm {kw['AlarmName']} not found.")
        alarm["StateValue"] = kw["StateValue"]
        alarm["StateReason"] = kw["StateReason"]
        return {}

    def put_anomaly_detector(self, **kw) -> dict:
        self._enter("put_anomaly_detector", kw)
        self.anomaly_detectors.append(dict(kw))
        return {}

    def delete_anomaly_detector(self, **kw) -> dict:
        self._enter("delete_anomaly_detector", kw)
        self.anomaly_detectors = [d for d in self.anomaly_detectors if d != kw]
        return {}


class FakePI(_Failing):
    """Performance Insights, keyed by ``DbiResourceId``. Unknown or disabled resources raise NotAuthorizedException."""

    def __init__(self):
        super().__init__()
        self.loads: dict[str, tuple[float, list[tuple[str, float]]]] = {}

    def set_load(self, resource_id: str, total: float, statements: list[tuple[str, float]]) -> None:
        self.loads[resource_id] = (total, list(statements))

    def disable(self, resource_id: str) -> None:
        self.loads.pop(resource_id, None)

    def _load(self, op: str, identifier: str) -> tuple[float, list[tuple[str, float]]]:
        if identifier not in self.loads:
            raise _error(op, "NotAuthorizedException", "The specified resource is not authorized for this account")
        return self.loads[identifier]

    def describe_dimension_keys(self, **kw) -> dict:
        self._enter("describe_dimension_keys", kw)
        _, statements = self._load("describe_dimension_keys", kw["Identifier"])
        limit = kw.get("MaxResults") or kw.get("GroupBy", {}).get("Limit") or 10
        top = sorted(statements, key=lambda s: -s[1])[:limit]
        return {"AlignedStartTime": kw["StartTime"], "AlignedEndTime": kw["EndTime"],
                "Keys": [{"Dimensions": {"db.sql_tokenized.statement": text,
                                         "db.sql_tokenized.id": f"{abs(hash(text)):x}"}, "Total": value}
                         for text, value in top]}

    def get_resource_metrics(self, **kw) -> dict:
        self._enter("get_resource_metrics", kw)
        total, _ = self._load("get_resource_metrics", kw["Identifier"])
        period = timedelta(seconds=kw.get("PeriodInSeconds", 60))
        stamps, ts = [], kw["StartTime"]
        while ts < kw["EndTime"]:
            stamps.append(ts)
            ts += period
        return {"AlignedStartTime": kw["StartTime"], "AlignedEndTime": kw["EndTime"], "Identifier": kw["Identifier"],
                "MetricList": [{"Key": {"Metric": q["Metric"]},
                                "DataPoints": [{"Timestamp": t, "Value": total} for t in stamps]}
                               for q in kw["MetricQueries"]]}


class FakeSQS:
    def __init__(self):
        self.messages: dict[str, dict] = {}  # message id -> {"queue", "body", "visible", "handle"}
        self.deleted: set[str] = set()
        self.calls: list[tuple[str, dict]] = []

    def send(self, queue_url: str, body: str) -> str:
        mid = str(uuid.uuid4())
        self.messages[mid] = {"queue": queue_url, "body": body, "visible": True, "handle": None}
        return mid

    def receive_message(self, **kw) -> dict:
        self.calls.append(("receive_message", dict(kw)))
        out = []
        for mid, m in self.messages.items():
            if len(out) >= kw.get("MaxNumberOfMessages", 1):
                break
            if m["queue"] == kw["QueueUrl"] and m["visible"] and mid not in self.deleted:
                m["visible"] = False
                m["handle"] = f"rh-{uuid.uuid4()}"
                out.append({"MessageId": mid, "ReceiptHandle": m["handle"], "Body": m["body"]})
        return {"Messages": out} if out else {}

    def _by_handle(self, handle: str) -> tuple[str, dict]:
        for mid, m in self.messages.items():
            if m["handle"] == handle:
                return mid, m
        raise _error("delete_message", "ReceiptHandleIsInvalid", "The input receipt handle is invalid.")

    def delete_message(self, **kw) -> dict:
        self.calls.append(("delete_message", dict(kw)))
        mid, _ = self._by_handle(kw["ReceiptHandle"])
        self.deleted.add(mid)
        return {}

    def change_message_visibility(self, **kw) -> dict:
        self.calls.append(("change_message_visibility", dict(kw)))
        _, m = self._by_handle(kw["ReceiptHandle"])
        m["visible"] = kw["VisibilityTimeout"] == 0
        return {}

    def make_visible(self) -> None:
        """Simulate the visibility timeout expiring: every in-flight, undeleted message becomes receivable."""
        for m in self.messages.values():
            m["visible"] = True


class FakeSNS(_Failing):
    def __init__(self):
        super().__init__()
        self.published: list[dict] = []

    def fail_next(self, code: str, op: str = "publish") -> None:  # type: ignore[override]
        super().fail_next(op, code)

    def publish(self, **kw) -> dict:
        self._enter("publish", kw)
        self.published.append({"TopicArn": kw["TopicArn"], "Subject": kw.get("Subject"), "Message": kw["Message"]})
        return {"MessageId": str(uuid.uuid4())}

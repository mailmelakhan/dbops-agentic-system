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
    """Performance Insights, keyed by ``DbiResourceId``. Unknown or disabled resources raise NotAuthorizedException.

    ``set_load`` (part 4) gives a constant total load and ``(text, load)`` statements. ``set_statements`` gives
    statement dicts ``{id, text, load, stats, users, waits}``: ``stats`` maps a stat (its PI name, or the short name
    such as ``calls_per_sec``) to a value, or is None for an engine without per-statement stats; ``users`` and
    ``waits`` map a user or wait event to its share of that statement's load. ``set_counters`` gives per-minute
    series by counter name without the statistic (``db.User.numbackends``), oldest first and ending at the request's
    EndTime (the last value is the latest minute; a longer series is cut from the front); those names are what
    ``list_available_resource_metrics`` reports, and requesting any other counter raises InvalidArgumentException.
    ``describe_dimension_keys`` honours ``PartitionBy.Limit`` (PI's default 10): the most loaded partitions across
    the returned statements are kept.
    """

    def __init__(self):
        super().__init__()
        self.loads: dict[str, tuple[float, list[tuple[str, float]]]] = {}
        self.statements: dict[str, list[dict]] = {}
        self.counters: dict[str, dict[str, list[float]]] = {}

    def set_load(self, resource_id: str, total: float, statements: list[tuple[str, float]]) -> None:
        self.loads[resource_id] = (total, list(statements))

    def set_statements(self, resource_id: str, statements: list[dict]) -> None:
        self.statements[resource_id] = [dict(s) for s in statements]

    def set_counters(self, resource_id: str, series: dict[str, list[float]]) -> None:
        self.counters[resource_id] = {k: list(v) for k, v in series.items()}

    def disable(self, resource_id: str) -> None:
        for store in (self.loads, self.statements, self.counters):
            store.pop(resource_id, None)

    def _check(self, op: str, identifier: str) -> None:
        if not any(identifier in store for store in (self.loads, self.statements, self.counters)):
            raise _error(op, "NotAuthorizedException", "The specified resource is not authorized for this account")

    def _statements(self, identifier: str) -> list[dict]:
        if identifier in self.statements:
            return self.statements[identifier]
        _, stmts = self.loads.get(identifier, (0.0, []))
        return [{"id": f"{abs(hash(text)):x}", "text": text, "load": value, "stats": None, "users": {}, "waits": {}}
                for text, value in stmts]

    def _total(self, identifier: str) -> float:
        if identifier in self.loads:
            return self.loads[identifier][0]
        return sum(s["load"] for s in self.statements.get(identifier, []))

    @staticmethod
    def _stat(stats: dict, name: str):
        if name in stats:
            return stats[name]
        short = name.removeprefix("db.sql_tokenized.stats.").removesuffix(".avg")
        return stats.get(short)

    def describe_dimension_keys(self, **kw) -> dict:
        self._enter("describe_dimension_keys", kw)
        self._check("describe_dimension_keys", kw["Identifier"])
        limit = min(kw.get("MaxResults") or 25, kw.get("GroupBy", {}).get("Limit") or 10)
        top = sorted(self._statements(kw["Identifier"]), key=lambda s: -s["load"])[:limit]
        part = kw.get("PartitionBy", {}).get("Group")
        field = {"db.user": "users", "db.wait_event": "waits"}.get(part)
        loads: dict[str, float] = {}
        if field:
            for s in top:
                for n, v in s.get(field, {}).items():
                    loads[n] = loads.get(n, 0.0) + v
        names = sorted(loads, key=lambda n: -loads[n])[:kw.get("PartitionBy", {}).get("Limit") or 10]
        out: dict = {"AlignedStartTime": kw["StartTime"], "AlignedEndTime": kw["EndTime"], "Keys": []}
        if part:
            out["PartitionKeys"] = [{"Dimensions": {f"{part}.name": n}} for n in names]
        for s in top:
            key: dict = {"Dimensions": {"db.sql_tokenized.statement": s["text"], "db.sql_tokenized.id": s["id"]},
                         "Total": s["load"]}
            if part:
                key["Partitions"] = [float(s.get(field, {}).get(n, 0.0)) for n in names]
            if kw.get("AdditionalMetrics") and s.get("stats") is not None:
                key["AdditionalMetrics"] = {m: v for m in kw["AdditionalMetrics"]
                                            if (v := self._stat(s["stats"], m)) is not None}
            out["Keys"].append(key)
        return out

    def list_available_resource_metrics(self, **kw) -> dict:
        self._enter("list_available_resource_metrics", kw)
        self._check("list_available_resource_metrics", kw["Identifier"])
        names = sorted(self.counters.get(kw["Identifier"], {})) if "db" in kw.get("MetricTypes", []) else []
        return {"Identifier": kw["Identifier"], "Metrics": [{"Metric": n, "Description": n, "Unit": "Count"}
                                                             for n in names]}

    def get_resource_metrics(self, **kw) -> dict:
        self._enter("get_resource_metrics", kw)
        identifier = kw["Identifier"]
        self._check("get_resource_metrics", identifier)
        period = timedelta(seconds=kw.get("PeriodInSeconds", 60))
        stamps, ts = [], kw["StartTime"]
        while ts < kw["EndTime"]:
            stamps.append(ts)
            ts += period
        counters = self.counters.get(identifier, {})

        def entry(metric: str, values: list[float], dims: dict | None = None) -> dict:
            key = {"Metric": metric, **({"Dimensions": dims} if dims else {})}
            n = min(len(values), len(stamps))  # the series ends at EndTime
            points = zip(stamps[len(stamps) - n:], values[len(values) - n:]) if n else []
            return {"Key": key, "DataPoints": [{"Timestamp": t, "Value": v} for t, v in points]}

        metric_list = []
        for q in kw["MetricQueries"]:
            metric = q["Metric"]
            if metric == "db.load.avg":
                total = self._total(identifier)
                metric_list.append(entry(metric, [total] * len(stamps)))
                group = q.get("GroupBy", {}).get("Group")
                if group == "db.wait_event":  # one more entry per wait event, like PI
                    waits: dict[str, float] = {}
                    for s in self._statements(identifier):
                        for w, v in s.get("waits", {}).items():
                            waits[w] = waits.get(w, 0.0) + v
                    top = sorted(waits.items(), key=lambda kv: -kv[1])[:q["GroupBy"].get("Limit", 10)]
                    metric_list += [entry(metric, [v] * len(stamps), {"db.wait_event.name": w}) for w, v in top]
                continue
            base = metric.rsplit(".", 1)[0]
            if base not in counters:
                raise _error("get_resource_metrics", "InvalidArgumentException",
                             f"Metric {metric} is not available for {identifier}")
            metric_list.append(entry(metric, counters[base]))
        return {"AlignedStartTime": kw["StartTime"], "AlignedEndTime": kw["EndTime"], "Identifier": identifier,
                "MetricList": metric_list}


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

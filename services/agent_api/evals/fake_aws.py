"""A fake `call_aws` Strands tool: translates AWS CLI commands into FakeRds calls (and canned CloudWatch)."""

import json
import re
import shlex
from datetime import UTC, datetime, timedelta
from typing import Any

from botocore.exceptions import ClientError
from dbops_core_testing.fakes_rds import FakeRds
from fakes import mcp_error_text, mcp_text
from strands import tool

from evals.fake_dynamodb import FakeDynamoDb
from evals.fleet import NOW, RED_DB, THROTTLED_TABLE, cpu_series, throttle_series

_IGNORED = {"region", "output", "profile", "no-cli-pager", "no-paginate", "debug", "query"}
_TIME_FLAGS = {"start-time", "end-time"}


def _pascal(flag: str) -> str:
    parts = flag.split("-")
    return "".join("DB" if i == 0 and p == "db" else p.capitalize() for i, p in enumerate(parts))


def _time(value: str) -> datetime | str:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return value
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _shorthand(item: str) -> dict:
    """`Name=x,Values=a,b` -> {"Name": "x", "Values": ["a", "b"]}; `Key=k,Value=v` -> {"Key": "k", "Value": "v"}."""
    out: dict[str, Any] = {}
    last = None
    for seg in item.split(","):
        if "=" in seg:
            last, _, val = seg.partition("=")
            out[last] = [val] if last == "Values" else val
        elif last == "Values":
            out[last].append(seg)
        elif last is not None:
            out[last] += "," + seg
    return out


def _structured(value: Any) -> Any:
    """A flag value (one word, or a list of words) as boto expects: JSON text parsed, shorthand turned into dicts."""
    words = value if isinstance(value, list) else [value]
    if len(words) == 1 and isinstance(words[0], str) and words[0].lstrip().startswith(("[", "{")):
        return json.loads(words[0])
    if all(isinstance(w, str) and "=" in w for w in words):
        return [_shorthand(w) for w in words]
    return value if not isinstance(value, list) else " ".join(words)


_STRUCTURED = {"Filters", "Tags", "TagList", "Dimensions"}


def cli_to_call(command: str) -> tuple[str, str, dict]:
    """`aws <service> <op> --flag value ...` -> (service, snake_case op, boto kwargs). Unknown flags are ignored."""
    words = shlex.split(command)
    if len(words) < 3 or words[0] != "aws":
        raise ValueError(f"not an aws command: {command}")
    service, op = words[1], words[2].replace("-", "_")
    kwargs: dict[str, Any] = {}
    rest, i = words[3:], 0
    while i < len(rest):
        word = rest[i]
        i += 1
        if not word.startswith("--"):
            continue
        flag = word[2:]
        values: list[str] = []
        while i < len(rest) and not rest[i].startswith("--"):
            values.append(rest[i])
            i += 1
        if flag in _IGNORED:
            continue
        name = _pascal(flag)
        value: Any = True if not values else values[0] if len(values) == 1 else values
        if name in _STRUCTURED and values:
            try:
                value = _structured(value)
            except ValueError:
                pass
        kwargs[name] = _time(value) if flag in _TIME_FLAGS and isinstance(value, str) else value
    return service, op, kwargs


def _plain(body: Any) -> Any:
    """JSON-safe copy of a response body (datetimes become ISO strings)."""
    return json.loads(json.dumps(body, default=lambda o: o.isoformat() if isinstance(o, datetime) else str(o)))


def _dimension(kwargs: dict) -> str:
    """The DBInstanceIdentifier/DBClusterIdentifier dimension value (shorthand or JSON form)."""
    dims = kwargs.get("Dimensions", [])
    for d in dims if isinstance(dims, list) else []:
        if isinstance(d, dict) and d.get("Name") in ("DBInstanceIdentifier", "DBClusterIdentifier"):
            return str(d.get("Value", ""))
    match = re.search(r"Value=([^,\s]+)", str(dims))
    return match.group(1) if match else ""


def _table_dimension(kwargs: dict) -> str:
    dims = kwargs.get("Dimensions", [])
    for d in dims if isinstance(dims, list) else []:
        if isinstance(d, dict) and d.get("Name") == "TableName":
            return str(d.get("Value", ""))
    match = re.search(r"Name=TableName,Value=([^,\s]+)", str(dims))
    return match.group(1) if match else ""


def _cloudwatch(op: str, kwargs: dict, rds: FakeRds) -> dict:
    if op == "get_metric_statistics":
        metric = kwargs.get("MetricName", "")
        points: list[dict] = []
        if kwargs.get("Namespace") == "AWS/DynamoDB":
            if metric in ("ThrottledRequests", "ReadThrottleEvents", "WriteThrottleEvents"):
                end = kwargs.get("EndTime", NOW)
                start = kwargs.get("StartTime", end - timedelta(hours=3))
                points = throttle_series(_table_dimension(kwargs), start, end, int(kwargs.get("Period", 3600)))
        elif metric == "CPUUtilization":
            end = kwargs.get("EndTime", NOW)
            start = kwargs.get("StartTime", end - timedelta(hours=3))
            points = cpu_series(_dimension(kwargs), start, end, int(kwargs.get("Period", 3600)))
        return {"Label": metric, "Datapoints": points}
    if op == "describe_alarms":
        return {"MetricAlarms": [{
            "AlarmName": f"dbops-{RED_DB}-cpu", "Namespace": "AWS/RDS", "MetricName": "CPUUtilization",
            "Dimensions": [{"Name": "DBInstanceIdentifier", "Value": RED_DB}], "StateValue": "ALARM",
            "Threshold": 80.0, "ComparisonOperator": "GreaterThanThreshold", "Statistic": "Average",
            "Period": 300, "EvaluationPeriods": 3, "StateUpdatedTimestamp": NOW - timedelta(hours=2)}, {
            "AlarmName": f"dbops-{THROTTLED_TABLE}-throttles", "Namespace": "AWS/DynamoDB",
            "MetricName": "ThrottledRequests", "Dimensions": [{"Name": "TableName", "Value": THROTTLED_TABLE}],
            "StateValue": "ALARM", "Threshold": 10.0, "ComparisonOperator": "GreaterThanThreshold",
            "Statistic": "Sum", "Period": 300, "EvaluationPeriods": 3,
            "StateUpdatedTimestamp": NOW - timedelta(hours=1)}]}
    if op == "list_metrics":
        return {"Metrics": [{"Namespace": "AWS/RDS", "MetricName": m,
                             "Dimensions": [{"Name": "DBInstanceIdentifier", "Value": ident}]}
                            for ident in rds.instances for m in ("CPUUtilization", "FreeStorageSpace")]}
    raise AttributeError(op)


def call_aws_tool(rds: FakeRds, dynamodb: FakeDynamoDb | None = None):
    """A Strands tool named `call_aws` (same signature and result shape as tests/fakes.py:fake_call_aws) over `rds`
    and, if given, `dynamodb` (which has no item operations at all).

    `.commands` lists every command it was given, `.ops` the snake_case operations dispatched to the fakes."""
    commands: list[str] = []
    ops: list[str] = []

    @tool(name="call_aws")
    def call_aws(command: str, max_results: int | None = None) -> dict:
        """Run one AWS CLI command.

        Args:
            command: The full AWS CLI command.
            max_results: Optional limit for number of results.
        """
        commands.append(command)
        try:
            service, op, kwargs = cli_to_call(command)
            if service == "rds" and not op.startswith("_") and callable(getattr(rds, op, None)):
                ops.append(op)
                body = getattr(rds, op)(**kwargs)
            elif (service == "dynamodb" and dynamodb is not None and not op.startswith("_")
                  and op not in ("add_table", "arn") and callable(getattr(dynamodb, op, None))):
                ops.append(op)
                body = getattr(dynamodb, op)(**kwargs)
            elif service == "cloudwatch":
                body = _cloudwatch(op, kwargs, rds)
            else:
                raise AttributeError(op)
        except ClientError as exc:
            err = exc.response["Error"]
            text = mcp_error_text(command, code=err["Code"], message=err["Message"])
            return {"status": "success", "content": [{"text": text}], "isError": False}
        except Exception:  # noqa: BLE001 - a bad command (missing arg, bad shape) is a CLI rejection, never a raise
            return {"status": "success", "content": [{"text": mcp_error_text(command, validation=True)}],
                    "isError": False}
        body = _plain(body)
        return {"status": "success", "content": [{"text": mcp_text(body, command)}],
                "structuredContent": {"result": [{"raw": body}]}, "isError": False}

    call_aws.commands = commands
    call_aws.ops = ops
    return call_aws

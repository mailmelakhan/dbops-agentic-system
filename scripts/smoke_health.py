"""Smoke test of health-analytics against real AWS (never run in CI; with --force-alarm it changes a real alarm).

Needs infra/health-alerts.yaml deployed in --region (and the topic in the home region) and one tagged database.
Run it inside the health-analytics container: it uses that container's AWS profile (health-analytics' own
principal, which may write only `dbops-*` alarms) and reaches the service on localhost:

    docker compose exec health-analytics python /app/scripts/smoke_health.py \\
        --health-url http://localhost:8000 --user lakhan --region us-east-1 --identifier my-tagged-db \\
        [--force-alarm]

1. Waits (up to 15 minutes) for the reconciler to create the `dbops-*` alarms of --identifier (a DB instance:
   clusters get no alarms of their own), and for /fleet/{identifier}/alarms to list them.
2. With --force-alarm: lowers the cpu-warning alarm's threshold to 0 (CPU is always >= 0, so it goes to ALARM
   after DatapointsToAlarm periods), waits for the panel to show it (the alarm's state ALARM on
   /fleet/{identifier}/alarms and the database's /fleet row status not OK), then asks you to confirm the SNS message
   arrived. The reconciler puts the threshold back on its next run, so the forced threshold is re-applied while
   waiting. The alarm's original PutMetricAlarm arguments are restored in a `finally`, whatever happens; the script
   refuses any alarm whose name doesn't start with `dbops-`.
Exits 1 on a timeout or an unexpected answer. Reads DBOPS_SERVICE_TOKEN from the environment.
"""

import argparse
import os
import sys
import time

import boto3
import httpx
from health_analytics.alarms import PREFIX, alarm_name

TIMEOUT_S = 15 * 60
POLL_S = 15
# DescribeAlarms fields that PutMetricAlarm takes back unchanged (Tags are only applied on create).
PUT_FIELDS = ("AlarmName", "AlarmDescription", "ActionsEnabled", "OKActions", "AlarmActions",
              "InsufficientDataActions", "MetricName", "Namespace", "Statistic", "ExtendedStatistic", "Dimensions",
              "Period", "Unit", "EvaluationPeriods", "DatapointsToAlarm", "Threshold", "ComparisonOperator",
              "TreatMissingData", "EvaluateLowSampleCountPercentile", "Metrics", "ThresholdMetricId")


class SmokeFailed(Exception):
    pass


def dbops_only(name: str) -> str:
    if not name.startswith(PREFIX):
        raise SmokeFailed(f"refusing to touch {name!r}: not a {PREFIX}* alarm")
    return name


def put_kwargs(described: dict) -> dict:
    """The PutMetricAlarm arguments that recreate an alarm exactly as DescribeAlarms returned it."""
    kwargs = {k: described[k] for k in PUT_FIELDS if k in described}
    if not kwargs.get("Metrics"):  # a single-metric alarm: Metrics must be absent, not []
        kwargs.pop("Metrics", None)
        kwargs.pop("ThresholdMetricId", None)
    return kwargs


def wait_for(what: str, check, timeout_s: float = TIMEOUT_S, every=None):
    """Calls check() every POLL_S seconds (and every() before each try) until it returns something truthy."""
    deadline = time.monotonic() + timeout_s
    while True:
        if every:
            every()
        got = check()
        if got:
            print(f"  ok: {what}")
            return got
        if time.monotonic() > deadline:
            raise SmokeFailed(f"timed out after {timeout_s // 60:.0f} min waiting for {what}")
        time.sleep(POLL_S)


class Smoke:
    def __init__(self, args):
        self.args = args
        self.ident = args.identifier.lower()
        self.cw = boto3.client("cloudwatch", region_name=args.region)
        token = os.environ.get("DBOPS_SERVICE_TOKEN", "")
        self.http = httpx.Client(base_url=args.health_url, timeout=30,
                                 headers={"X-DBOps-User": args.user, "X-DBOps-Service-Token": token})
        self.cpu_warning = dbops_only(alarm_name(args.region, "instance", self.ident, "cpu", "warning"))

    # ---- reads
    def aws_alarms(self) -> dict[str, dict]:
        prefix = f"{PREFIX}{self.args.region}-instance-{self.ident}-"
        found: dict[str, dict] = {}
        for page in self.cw.get_paginator("describe_alarms").paginate(AlarmNamePrefix=prefix):
            for a in page.get("MetricAlarms", []):
                found[a["AlarmName"]] = a
        return found

    def panel_alarms(self) -> list[dict]:
        r = self.http.get(f"/fleet/{self.ident}/alarms", params={"region": self.args.region})
        if r.status_code in (404, 503):  # not polled yet, or no fresh poll
            return []
        r.raise_for_status()
        return r.json()

    def row_status(self) -> str | None:
        r = self.http.get("/fleet")
        if r.status_code == 503:
            return None
        r.raise_for_status()
        for row in r.json()["databases"]:
            if row["identifier"].lower() == self.ident and row["region"] == self.args.region:
                return row["status"]
        return None

    # ---- steps
    def wait_for_alarms(self) -> None:
        print(f"waiting for the dbops-* alarms of {self.ident} in {self.args.region}")
        def created():
            found = self.aws_alarms()
            return found if self.cpu_warning in found else None

        alarms = wait_for(f"{self.cpu_warning} exists", created)
        for name in sorted(alarms):
            print(f"    {name}: {alarms[name]['StateValue']}")
        wait_for("the panel lists the alarms",
                 lambda: {a["name"] for a in self.panel_alarms()} >= {self.cpu_warning})

    def force_alarm(self) -> None:
        (original,) = self.cw.describe_alarms(AlarmNames=[self.cpu_warning])["MetricAlarms"]
        restore = put_kwargs(original)
        forced = {**restore, "Threshold": 0.0}
        dbops_only(restore["AlarmName"])

        def keep_forced():  # the reconciler restores the configured threshold on its next run
            (now,) = self.cw.describe_alarms(AlarmNames=[self.cpu_warning])["MetricAlarms"]
            if now["Threshold"] != 0.0:
                self.cw.put_metric_alarm(**forced)
                print("  (threshold forced to 0)")

        try:
            print(f"forcing {self.cpu_warning} to ALARM (threshold {original['Threshold']} -> 0)")

            def shown():
                state = {a["name"]: a["state"] for a in self.panel_alarms()}.get(self.cpu_warning)
                status = self.row_status()
                print(f"    panel: alarm {state}, row status {status}")
                return state == "ALARM" and status not in (None, "OK")

            wait_for("the panel shows the alarm (ALARM, row not OK)", shown, every=keep_forced)
            answer = input("Did the SNS message for this alarm arrive (email / SMS / chat)? [y/N] ")
            if answer.strip().lower() != "y":
                raise SmokeFailed("SNS message not confirmed")
        finally:
            self.cw.put_metric_alarm(**restore)
            print(f"restored {self.cpu_warning} (threshold {original['Threshold']})")

    def run(self) -> None:
        self.wait_for_alarms()
        if self.args.force_alarm:
            self.force_alarm()
        print("smoke passed")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--health-url", required=True)
    p.add_argument("--user", required=True)
    p.add_argument("--region", required=True)
    p.add_argument("--identifier", required=True, help="a tagged DB instance")
    p.add_argument("--force-alarm", action="store_true")
    args = p.parse_args(argv)
    try:
        Smoke(args).run()
    except SmokeFailed as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

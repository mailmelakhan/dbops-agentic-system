"""Smoke test of the executor against real AWS (never run in CI; it changes real, tagged databases).

Run it inside the agent-api container, which can reach both services (neither is published to the host):

    docker compose exec agent-api python /app/scripts/smoke_executor.py \\
        --base-url http://localhost:8000 --executor-url http://executor:8000 \\
        --user ankit --approver lakhan --instance <tagged db instance> --cluster <tagged Aurora cluster>

Scenarios (spec 2026-12-03-executor-design.md §12), in order:
  tags        add a tag to --instance, then approve its rollback
  snapshot    snapshot --instance, then approve its delete rollback
  restore     restore-test --instance and --cluster (each from its latest snapshot)
  resize      resize --instance --to-class with next_window, cancel it (if the maintenance window opens first
              and the resize applies, that is reported and rolled back); then resize now and roll it back

Each CR is proposed through an agent-api run (the LLM is asked to call the propose tool), or, with --direct,
built in-process with agent-api's Proposer (same reads and validation, no LLM) and inserted into Postgres. It is
approved as --approver through the executor, and its progress is printed until it ends; then its audit rows.
Exits 1 on any unexpected status. --user must be PRIVILEGED for the restore and resize scenarios, and --approver
a different PRIVILEGED user. Costs a few dollars of instance time (two restores, one resize); see the README.
Reads DBOPS_SERVICE_TOKEN from the environment (set in the agent-api container).
"""

import argparse
import json
import os
import sys
import time
from datetime import UTC, datetime

import httpx

ENDED = {"succeeded", "failed", "cancelled", "failed_cleanup_pending", "rejected", "withdrawn"}
SCENARIOS = ("tags", "snapshot", "restore", "resize")
ASK = {
    "modify_tags": "Please propose adding the tag {tag}={value} to {db}. Use the propose tool, don't ask me.",
    "create_snapshot": "Please propose a manual snapshot of {db}. Use the propose tool, don't ask me.",
    "restore_test": "Please propose a restore test of {db} from its latest snapshot. Use the propose tool.",
    "modify_instance_class": "Please propose resizing the DB instance {db} to {to_class}. Use the propose tool.",
}


class SmokeFailed(Exception):
    pass


class Smoke:
    def __init__(self, args):
        self.args = args
        token = os.environ.get("DBOPS_SERVICE_TOKEN", "")
        self.agent = {u: httpx.Client(base_url=args.base_url, timeout=60,
                                      headers={"X-DBOps-User": u, "X-DBOps-Service-Token": token})
                      for u in (args.user, args.approver)}
        self.executor = httpx.Client(base_url=args.executor_url, timeout=60,
                                     headers={"X-DBOps-User": args.approver, "X-DBOps-Service-Token": token})
        self.proposer = self._direct_proposer() if args.direct else None
        self.stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")

    # ---- proposing
    def _direct_proposer(self):
        """agent-api's own Proposer, built like agent_api.main does (read-only AWS profile, same Postgres)."""
        from functools import partial

        import boto3
        import yaml
        from agent_api.proposals import Proposer
        from agent_api.settings import load_settings
        from agent_api.store import Store
        from dbops_core.scope import ScopeResolver

        settings = load_settings(os.environ)
        rds = partial(boto3.client, "rds")

        def client(region):
            return rds(region_name=region)

        scope = ScopeResolver(client, settings.aws_regions, settings.scope_tag_key, settings.scope_tag_value)
        prices = yaml.safe_load(settings.prices_file.read_text()) or {}
        return Proposer(scope, client, Store(settings.database_url).engine, prices, regions=settings.aws_regions,
                        scope_tag_key=settings.scope_tag_key, scope_tag_value=settings.scope_tag_value)

    def propose(self, change_type: str, db: str, **kw) -> str:
        if self.proposer is not None:
            from pathlib import Path

            from dbops_core.identity import Caller, load_roles

            roles = load_roles(Path(os.environ.get("DBOPS_USERS_FILE", "/config/users.yaml")))
            caller = Caller(self.args.user, roles[self.args.user])
            if change_type == "modify_tags":
                cr = self.proposer.modify_tags(caller, None, db, {kw["tag"]: kw["value"]}, [])
            elif change_type == "create_snapshot":
                cr = self.proposer.create_snapshot(caller, None, db)
            elif change_type == "restore_test":
                cr = self.proposer.restore_test(caller, None, db, None)
            else:
                cr = self.proposer.modify_instance_class(caller, None, db, kw["to_class"])
            print(f"  proposed {cr['id']} directly")
            return cr["id"]
        return self._propose_by_chat(change_type, ASK[change_type].format(db=db, **kw))

    def _propose_by_chat(self, change_type: str, text: str) -> str:
        http = self.agent[self.args.user]
        conv = http.post("/conversations").raise_for_status().json()
        print(f"  > {text}")
        run = http.post(f"/conversations/{conv['id']}/runs", json={"message": text}).raise_for_status().json()
        seq, deadline, cr_id = 0, time.monotonic() + 360, None
        while time.monotonic() < deadline:
            body = http.get(f"/runs/{run['run_id']}/events", params={"after_seq": seq}).raise_for_status().json()
            for event in body["events"]:
                seq = event["seq"]
                if event["type"] == "change_proposed" and event["change_type"] == change_type:
                    cr_id = event["change_request_id"]
                if event["type"] in ("run_completed", "run_failed", "run_cancelled"):
                    if cr_id is None:
                        raise SmokeFailed(f"the run ended ({event['type']}) without proposing {change_type}: "
                                          f"{event.get('error', '')}")
                    print(f"  proposed {cr_id} through agent-api")
                    return cr_id
            time.sleep(1)
        raise SmokeFailed("timed out waiting for the agent-api run")

    def rollback(self, cr_id: str) -> str:
        r = self.agent[self.args.user].post(f"/change-requests/{cr_id}/rollback")
        if r.status_code != 201:
            raise SmokeFailed(f"rollback of {cr_id}: {r.status_code} {r.text}")
        rb = r.json()["change_request_id"]
        print(f"  proposed rollback {rb} of {cr_id}")
        return rb

    # ---- deciding and watching
    def approve(self, cr_id: str, mode: str = "now", expect: tuple[str, ...] = ("executing", "scheduled")) -> None:
        body = {"mode": mode, "override_reason": "executor smoke test"}
        r = self.executor.post(f"/change-requests/{cr_id}/approve", json=body)
        if r.status_code != 202 or r.json()["status"] not in expect:
            raise SmokeFailed(f"approve {cr_id} ({mode}): {r.status_code} {r.text}")
        print(f"  approved {cr_id} ({mode}): {r.json()['status']}")

    def cancel(self, cr_id: str) -> bool:
        """True when the cancel was accepted; False when the CR already left `scheduled` (409 invalid_state)."""
        r = self.executor.post(f"/change-requests/{cr_id}/cancel", json={"reason": "executor smoke test"})
        if r.status_code == 409 and r.json()["error"]["code"] == "invalid_state":
            print(f"  cancel of {cr_id} refused: {r.json()['error']['message']}")
            return False
        if r.status_code != 202:
            raise SmokeFailed(f"cancel {cr_id}: {r.status_code} {r.text}")
        print(f"  cancel requested for {cr_id}")
        return True

    def get(self, cr_id: str) -> dict:
        return self.agent[self.args.approver].get(f"/change-requests/{cr_id}").raise_for_status().json()

    def wait(self, cr_id: str, until: set[str], expect: str | set[str]) -> dict:
        deadline, last = time.monotonic() + self.args.timeout_minutes * 60, None
        while time.monotonic() < deadline:
            cr = self.get(cr_id)
            shown = (cr["status"], json.dumps(cr["progress"]))
            if shown != last:
                steps = " ".join(f"{p['step']}:{p['state']}" for p in cr["progress"])
                print(f"  {cr_id} {cr['status']:<22} {steps}")
                last = shown
            if cr["status"] in until:
                self.print_audit(cr)
                if cr["status"] not in ({expect} if isinstance(expect, str) else expect):
                    raise SmokeFailed(f"{cr_id} ended {cr['status']}, expected {expect}: {cr['status_reason']}")
                return cr
            time.sleep(self.args.poll_seconds)
        raise SmokeFailed(f"timed out waiting for {cr_id} to reach {expect}")

    def print_audit(self, cr: dict) -> None:
        r = self.agent[self.args.approver].get("/audit", params={"database": cr["database"]["identifier"],
                                                                 "limit": 200})
        rows = [a for a in r.raise_for_status().json()["items"] if a["change_request_id"] == cr["id"]]
        for a in reversed(rows):
            tool = f" {a['tool']}" if a["tool"] else ""
            print(f"    audit {a['ts']} {a['user']:<9} {a['action']}{tool} [{a['result']}] {a['detail']}")

    def run_change(self, cr_id: str, mode: str = "now") -> dict:
        self.approve(cr_id, mode)
        return self.wait(cr_id, ENDED, "succeeded")

    # ---- scenarios
    def tags(self) -> None:
        cr = self.propose("modify_tags", self.args.instance, tag="dbops:smoke", value=self.stamp)
        self.run_change(cr)
        self.run_change(self.rollback(cr))

    def snapshot(self) -> None:
        cr = self.propose("create_snapshot", self.args.instance)
        self.run_change(cr)
        self.run_change(self.rollback(cr))

    def restore(self) -> None:
        for db in (self.args.instance, self.args.cluster):
            cr = self.propose("restore_test", db)
            done = self.run_change(cr)
            print(f"  result: {json.dumps(done['result'])}")

    def resize(self) -> None:
        a = self.args
        cr = self.propose("modify_instance_class", a.instance, to_class=a.to_class)
        self.approve(cr, "next_window", expect=("scheduled", "executing"))
        # If the maintenance window opens during the run, the change may start (or apply) before the cancel lands.
        # That is reported, not failed: the resize then succeeded and is rolled back below.
        cancelled = self.cancel(cr) if self.get(cr)["status"] == "scheduled" else False
        done = self.wait(cr, ENDED, {"cancelled", "succeeded"} if cancelled else {"succeeded"})
        if done["status"] == "succeeded":
            print(f"  NOTE: the maintenance window opened during the run; {cr} applied instead of being "
                  f"cancelled ({done['status_reason']}). Rolling it back.")
            self.run_change(self.rollback(cr))
        cr = self.propose("modify_instance_class", a.instance, to_class=a.to_class)
        self.run_change(cr)
        self.run_change(self.rollback(cr))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base-url", default="http://localhost:8000", help="agent-api")
    ap.add_argument("--executor-url", default="http://executor:8000")
    ap.add_argument("--user", required=True, help="the requester (PRIVILEGED for restore and resize)")
    ap.add_argument("--approver", required=True, help="a different PRIVILEGED user")
    ap.add_argument("--instance", required=True, help="a small DB instance carrying the scope tag")
    ap.add_argument("--cluster", required=True, help="a small Aurora cluster carrying the scope tag")
    ap.add_argument("--to-class", default="db.t4g.small", help="resize target for --instance")
    ap.add_argument("--direct", action="store_true", help="insert CRs directly instead of through an LLM run")
    ap.add_argument("--only", action="append", choices=SCENARIOS, help="run only these scenarios (repeatable)")
    ap.add_argument("--timeout-minutes", type=float, default=90, help="per CR")
    ap.add_argument("--poll-seconds", type=float, default=10)
    args = ap.parse_args(argv)
    if args.user == args.approver:
        ap.error("--approver must differ from --user (self-approval is refused)")

    smoke = Smoke(args)
    for name in args.only or SCENARIOS:
        print(f"== {name}")
        try:
            getattr(smoke, name)()
        except (SmokeFailed, httpx.HTTPError) as exc:
            print(f"FAILED {name}: {exc}", file=sys.stderr)
            return 1
    print("== all scenarios passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())

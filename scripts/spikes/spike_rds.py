"""Throwaway real-AWS spikes for the executor (spec section 13).

Creates small RDS resources tagged dbops:spike=true in us-east-1 using the
`default` profile, checks AWS behaviour, and deletes everything with `down`.
Every subcommand is resumable: state is re-read from AWS, never remembered.

    uv run python scripts/spikes/spike_rds.py up | cancel-check | restore-check
                                              | events | iam-check | down
"""
import json
import secrets
import sys
import time

import boto3
from botocore.exceptions import ClientError

REGION = "us-east-1"
SESSION = boto3.Session(profile_name="default")
rds = SESSION.client("rds", region_name=REGION)
ec2 = SESSION.client("ec2", region_name=REGION)
iam = SESSION.client("iam", region_name=REGION)

PG = "dbops-spike-pg"
AURORA = "dbops-spike-aurora"
AURORA_MEMBER = "dbops-spike-aurora-1"
PG_SNAP = "dbops-spike-pg-snap"
AURORA_SNAP = "dbops-spike-aurora-snap"
PG_RESTORE = "dbops-spike-pg-restore"
AURORA_RESTORE = "dbops-spike-aurora-restore"
SUBNET_GROUP = "dbops-spike-subnets"
SPIKE_TAGS = [
    {"Key": "dbops:spike", "Value": "true"},
    {"Key": "dbops:managed", "Value": "true"},
]
RESTORE_TAGS = [
    {"Key": "dbops:spike", "Value": "true"},
    {"Key": "dbops:restore-test", "Value": "true"},
]
POLL = 20


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def is_spike(tags):
    return {"Key": "dbops:spike", "Value": "true"} in (tags or [])


def get_instance(i):
    try:
        return rds.describe_db_instances(DBInstanceIdentifier=i)["DBInstances"][0]
    except rds.exceptions.DBInstanceNotFoundFault:
        return None


def get_cluster(c):
    try:
        return rds.describe_db_clusters(DBClusterIdentifier=c)["DBClusters"][0]
    except rds.exceptions.DBClusterNotFoundFault:
        return None


def get_snap(s):
    try:
        return rds.describe_db_snapshots(DBSnapshotIdentifier=s)["DBSnapshots"][0]
    except rds.exceptions.DBSnapshotNotFoundFault:
        return None


def get_csnap(s):
    try:
        return rds.describe_db_cluster_snapshots(DBClusterSnapshotIdentifier=s)["DBClusterSnapshots"][0]
    except rds.exceptions.DBClusterSnapshotNotFoundFault:
        return None


def wait(fn, ok, what, budget=540):
    """Poll fn() until ok(result); returns True, or False when the budget ends."""
    end = time.time() + budget
    while time.time() < end:
        r = fn()
        st = r and (r.get("DBInstanceStatus") or r.get("Status"))
        log(what, "->", st)
        if ok(r):
            return True
        time.sleep(POLL)
    return False


def inst_ok(i):
    return lambda: get_instance(i)


def net():
    vpc = ec2.describe_vpcs(Filters=[{"Name": "isDefault", "Values": ["true"]}])["Vpcs"][0]["VpcId"]
    subnets = ec2.describe_subnets(Filters=[{"Name": "vpc-id", "Values": [vpc]}])["Subnets"]
    sg = ec2.describe_security_groups(
        Filters=[{"Name": "vpc-id", "Values": [vpc]}, {"Name": "group-name", "Values": ["default"]}]
    )["SecurityGroups"][0]["GroupId"]
    return [s["SubnetId"] for s in subnets], sg


def ensure_subnet_group(subnet_ids):
    try:
        rds.describe_db_subnet_groups(DBSubnetGroupName=SUBNET_GROUP)
    except rds.exceptions.DBSubnetGroupNotFoundFault:
        rds.create_db_subnet_group(
            DBSubnetGroupName=SUBNET_GROUP,
            DBSubnetGroupDescription="dbops spike",
            SubnetIds=subnet_ids,
            Tags=SPIKE_TAGS,
        )
        log("created subnet group", SUBNET_GROUP)


def pw():
    return "Spike" + secrets.token_hex(12)


def up():
    subnet_ids, sg = net()
    ensure_subnet_group(subnet_ids)
    if not get_instance(PG):
        rds.create_db_instance(
            DBInstanceIdentifier=PG, Engine="postgres", DBInstanceClass="db.t4g.micro",
            AllocatedStorage=20, StorageType="gp3", MultiAZ=False, PubliclyAccessible=False,
            MasterUsername="spike", MasterUserPassword=pw(), DBSubnetGroupName=SUBNET_GROUP,
            VpcSecurityGroupIds=[sg], BackupRetentionPeriod=1, Tags=SPIKE_TAGS,
            CopyTagsToSnapshot=True,  # snapshots carry the scope tag, so the executor may restore from them
        )
        log("creating", PG)
    if not get_cluster(AURORA):
        rds.create_db_cluster(
            DBClusterIdentifier=AURORA, Engine="aurora-postgresql", MasterUsername="spike",
            MasterUserPassword=pw(), DBSubnetGroupName=SUBNET_GROUP, VpcSecurityGroupIds=[sg],
            BackupRetentionPeriod=1, Tags=SPIKE_TAGS, CopyTagsToSnapshot=True,
        )
        log("creating", AURORA)
    if not get_instance(AURORA_MEMBER):
        rds.create_db_instance(
            DBInstanceIdentifier=AURORA_MEMBER, DBClusterIdentifier=AURORA,
            Engine="aurora-postgresql", DBInstanceClass="db.t4g.medium",
            PubliclyAccessible=False, Tags=SPIKE_TAGS,
        )
        log("creating", AURORA_MEMBER)
    ok = wait(inst_ok(PG), lambda r: r and r["DBInstanceStatus"] == "available", PG) and \
        wait(inst_ok(AURORA_MEMBER), lambda r: r and r["DBInstanceStatus"] == "available", AURORA_MEMBER) and \
        wait(lambda: get_cluster(AURORA), lambda r: r and r["Status"] == "available", AURORA)
    if not ok:
        log("not yet available; re-run `up` to continue")
        sys.exit(2)
    if not get_snap(PG_SNAP):
        rds.create_db_snapshot(DBSnapshotIdentifier=PG_SNAP, DBInstanceIdentifier=PG, Tags=SPIKE_TAGS)
        log("snapshotting", PG)
    if not get_csnap(AURORA_SNAP):
        rds.create_db_cluster_snapshot(
            DBClusterSnapshotIdentifier=AURORA_SNAP, DBClusterIdentifier=AURORA, Tags=SPIKE_TAGS)
        log("snapshotting", AURORA)
    ok = wait(lambda: get_snap(PG_SNAP), lambda r: r and r["Status"] == "available", PG_SNAP) and \
        wait(lambda: get_csnap(AURORA_SNAP), lambda r: r and r["Status"] == "available", AURORA_SNAP)
    if not ok:
        log("snapshots not yet available; re-run `up`")
        sys.exit(2)
    print("identifiers:", PG, AURORA, AURORA_MEMBER, PG_SNAP, AURORA_SNAP)
    print("all available")


def pending():
    return get_instance(PG).get("PendingModifiedValues", {})


def cancel_check():
    i = get_instance(PG)
    print("before: class", i["DBInstanceClass"], "pending", i.get("PendingModifiedValues"))
    rds.modify_db_instance(DBInstanceIdentifier=PG, DBInstanceClass="db.t4g.small", ApplyImmediately=False)
    time.sleep(5)
    print("after set small: pending", pending())
    rds.modify_db_instance(DBInstanceIdentifier=PG, DBInstanceClass="db.t4g.micro", ApplyImmediately=False)
    end = time.time() + 300
    while True:
        p = pending()
        print(time.strftime("%H:%M:%S"), "after resubmit current class: pending", p, flush=True)
        if "DBInstanceClass" not in p:
            print("RESULT: cancel works (pending class cleared)")
            return
        if time.time() > end:
            print("RESULT: cancel FAILED (pending class still present)")
            sys.exit(3)
        time.sleep(15)


def restore_check():
    src = get_instance(PG)
    sg = [g["VpcSecurityGroupId"] for g in src["VpcSecurityGroups"]]
    sng = src["DBSubnetGroup"]["DBSubnetGroupName"]
    if not get_instance(PG_RESTORE):
        rds.restore_db_instance_from_db_snapshot(
            DBInstanceIdentifier=PG_RESTORE, DBSnapshotIdentifier=PG_SNAP,
            DBSubnetGroupName=sng, VpcSecurityGroupIds=sg, PubliclyAccessible=False,
            Tags=RESTORE_TAGS)
        log("restoring", PG_RESTORE)
    asrc = get_cluster(AURORA)
    asg = [g["VpcSecurityGroupId"] for g in asrc["VpcSecurityGroups"]]
    asng = asrc["DBSubnetGroup"]
    if not get_cluster(AURORA_RESTORE):
        rds.restore_db_cluster_from_snapshot(
            DBClusterIdentifier=AURORA_RESTORE, SnapshotIdentifier=AURORA_SNAP,
            Engine="aurora-postgresql", DBSubnetGroupName=asng, VpcSecurityGroupIds=asg,
            Tags=RESTORE_TAGS)
        log("restoring cluster", AURORA_RESTORE)
    if not get_instance(AURORA_RESTORE):
        # needs the cluster to be at least creating/available
        wait(lambda: get_cluster(AURORA_RESTORE), lambda r: r and r["Status"] == "available", AURORA_RESTORE, 480)
        rds.create_db_instance(
            DBInstanceIdentifier=AURORA_RESTORE, DBClusterIdentifier=AURORA_RESTORE,
            Engine="aurora-postgresql", DBInstanceClass="db.t4g.medium",
            PubliclyAccessible=False, Tags=RESTORE_TAGS)
        log("creating member", AURORA_RESTORE)
    ok = wait(inst_ok(PG_RESTORE), lambda r: r and r["DBInstanceStatus"] == "available", PG_RESTORE) and \
        wait(inst_ok(AURORA_RESTORE), lambda r: r and r["DBInstanceStatus"] == "available", AURORA_RESTORE)
    if not ok:
        log("not yet available; re-run `restore-check`")
        sys.exit(2)
    for i in (PG_RESTORE, AURORA_RESTORE):
        r = get_instance(i)
        print(i, r["DBInstanceStatus"], r["DBInstanceClass"], "public", r["PubliclyAccessible"],
              "subnetgroup", r["DBSubnetGroup"]["DBSubnetGroupName"],
              "sgs", [g["VpcSecurityGroupId"] for g in r["VpcSecurityGroups"]],
              "tags", r.get("TagList"))
    c = get_cluster(AURORA_RESTORE)
    print(AURORA_RESTORE, c["Status"], "tags", c.get("TagList"))
    print("both available")


def events():
    for stype, ids in (("db-instance", [PG_RESTORE, AURORA_RESTORE, PG, AURORA_MEMBER]),
                       ("db-cluster", [AURORA_RESTORE, AURORA])):
        for i in ids:
            ev = rds.describe_events(SourceType=stype, SourceIdentifier=i, Duration=1440)["Events"]
            print(f"== {stype} {i}: {len(ev)} events")
            for e in sorted(ev, key=lambda e: e["Date"]):
                print(" ", e["Date"].strftime("%H:%M:%S"), e["EventCategories"], e["Message"])


def draft_policy(acct):
    a = acct
    arn = lambda kind: f"arn:aws:rds:{REGION}:{a}:{kind}:*"
    return {"Version": "2012-10-17", "Statement": [
        {"Sid": "Read", "Effect": "Allow", "Action": [
            "rds:DescribeDBInstances", "rds:DescribeDBClusters", "rds:DescribeDBSnapshots",
            "rds:DescribeDBClusterSnapshots", "rds:DescribeEvents", "rds:ListTagsForResource"],
         "Resource": "*"},
        {"Sid": "ModifyScoped", "Effect": "Allow", "Action": "rds:ModifyDBInstance",
         "Resource": [arn("db"), arn("cluster")],
         "Condition": {"StringEquals": {"aws:ResourceTag/dbops:managed": "true"}}},
        {"Sid": "TagScoped", "Effect": "Allow",
         "Action": ["rds:AddTagsToResource", "rds:RemoveTagsFromResource"],
         "Resource": [arn("db"), arn("cluster")],
         "Condition": {"StringEquals": {"aws:ResourceTag/dbops:managed": "true"},
                       "ForAllValues:StringNotEquals": {"aws:TagKeys": ["dbops:managed"]}}},
        {"Sid": "SnapshotCreate", "Effect": "Allow",
         "Action": ["rds:CreateDBSnapshot", "rds:CreateDBClusterSnapshot"],
         "Resource": [arn("db"), arn("cluster")],
         "Condition": {"StringEquals": {"aws:ResourceTag/dbops:managed": "true"}}},
        {"Sid": "SnapshotCreateTarget", "Effect": "Allow",
         "Action": ["rds:CreateDBSnapshot", "rds:CreateDBClusterSnapshot", "rds:AddTagsToResource"],
         "Resource": [arn("snapshot"), arn("cluster-snapshot")],
         "Condition": {"StringEquals": {"aws:RequestTag/dbops:created-by": "executor"}}},
        {"Sid": "SnapshotDelete", "Effect": "Allow",
         "Action": ["rds:DeleteDBSnapshot", "rds:DeleteDBClusterSnapshot"],
         "Resource": [arn("snapshot"), arn("cluster-snapshot")],
         "Condition": {"StringEquals": {"aws:ResourceTag/dbops:created-by": "executor"}}},
        {"Sid": "RestoreCreate", "Effect": "Allow",
         "Action": ["rds:RestoreDBInstanceFromDBSnapshot", "rds:RestoreDBClusterFromSnapshot",
                    "rds:CreateDBInstance", "rds:AddTagsToResource"],
         "Resource": [arn("db"), arn("cluster")],
         "Condition": {"StringEquals": {"aws:RequestTag/dbops:restore-test": "true"}}},
        {"Sid": "RestoreReadSources", "Effect": "Allow",
         "Action": ["rds:RestoreDBInstanceFromDBSnapshot", "rds:RestoreDBClusterFromSnapshot",
                    "rds:CreateDBInstance"],
         "Resource": [arn("snapshot"), arn("cluster-snapshot"), arn("subgrp"), arn("pg"),
                      arn("cluster-pg"), arn("og"), arn("secgrp")]},
        {"Sid": "DeleteRestoreTest", "Effect": "Allow",
         "Action": ["rds:DeleteDBInstance", "rds:DeleteDBCluster"],
         "Resource": [arn("db"), arn("cluster")],
         "Condition": {"StringEquals": {"aws:ResourceTag/dbops:restore-test": "true"}}},
    ]}


def simulate(policy, action, resource, ctx):
    entries = []
    for k, v in ctx.items():
        entries.append({"ContextKeyName": k, "ContextKeyType": "stringList" if isinstance(v, list) else "string",
                        "ContextKeyValues": v if isinstance(v, list) else [v]})
    r = iam.simulate_custom_policy(
        PolicyInputList=[json.dumps(policy)], ActionNames=[action],
        ResourceArns=[resource], ContextEntries=entries)["EvaluationResults"][0]
    return r["EvalDecision"], [s["SourcePolicyId"] for s in r.get("MatchedStatements", [])], \
        r.get("MissingContextValues")


def iam_check():
    acct = SESSION.client("sts").get_caller_identity()["Account"]
    p = draft_policy(acct)
    db = f"arn:aws:rds:{REGION}:{acct}:db:x"
    cl = f"arn:aws:rds:{REGION}:{acct}:cluster:x"
    snap = f"arn:aws:rds:{REGION}:{acct}:snapshot:x"
    checks = [
        ("ModifyDBInstance on tagged instance", "rds:ModifyDBInstance", db, {"aws:ResourceTag/dbops:managed": "true"}, "allowed"),
        ("ModifyDBInstance on untagged instance", "rds:ModifyDBInstance", db, {}, "implicitDeny"),
        ("ModifyDBInstance on instance tagged managed=false", "rds:ModifyDBInstance", db, {"aws:ResourceTag/dbops:managed": "false"}, "implicitDeny"),
        ("DeleteDBInstance without restore-test tag", "rds:DeleteDBInstance", db, {"aws:ResourceTag/dbops:managed": "true"}, "implicitDeny"),
        ("DeleteDBInstance with restore-test=true", "rds:DeleteDBInstance", db, {"aws:ResourceTag/dbops:restore-test": "true"}, "allowed"),
        ("DeleteDBCluster without restore-test tag", "rds:DeleteDBCluster", cl, {}, "implicitDeny"),
        ("AddTagsToResource changing scope tag", "rds:AddTagsToResource", db,
         {"aws:ResourceTag/dbops:managed": "true", "aws:TagKeys": ["dbops:managed"]}, "implicitDeny"),
        ("AddTagsToResource on other tag", "rds:AddTagsToResource", db,
         {"aws:ResourceTag/dbops:managed": "true", "aws:TagKeys": ["team"]}, "allowed"),
        ("RemoveTagsFromResource scope tag", "rds:RemoveTagsFromResource", db,
         {"aws:ResourceTag/dbops:managed": "true", "aws:TagKeys": ["dbops:managed"]}, "implicitDeny"),
        ("RestoreDBInstanceFromDBSnapshot with RequestTag restore-test", "rds:RestoreDBInstanceFromDBSnapshot", db,
         {"aws:RequestTag/dbops:restore-test": "true", "aws:TagKeys": ["dbops:restore-test"]}, "allowed"),
        ("RestoreDBInstanceFromDBSnapshot without tag", "rds:RestoreDBInstanceFromDBSnapshot", db, {}, "implicitDeny"),
        ("CreateDBSnapshot on tagged source", "rds:CreateDBSnapshot", db, {"aws:ResourceTag/dbops:managed": "true"}, "allowed"),
        ("CreateDBSnapshot target with created-by=executor", "rds:CreateDBSnapshot", snap,
         {"aws:RequestTag/dbops:created-by": "executor"}, "allowed"),
        ("CreateDBSnapshot target without created-by", "rds:CreateDBSnapshot", snap, {}, "implicitDeny"),
        ("DeleteDBSnapshot created-by executor", "rds:DeleteDBSnapshot", snap, {"aws:ResourceTag/dbops:created-by": "executor"}, "allowed"),
        ("DeleteDBSnapshot not ours", "rds:DeleteDBSnapshot", snap, {}, "implicitDeny"),
    ]
    bad = 0
    for name, act, res, ctx, want in checks:
        got, matched, missing = simulate(p, act, res, ctx)
        flag = "OK  " if got == want else "FAIL"
        bad += got != want
        print(f"{flag} {name}: {got} (want {want}) matched={matched} missing={missing}")
    print("simulation mismatches:", bad)
    print("Draft policy used:\n", json.dumps(p, indent=1))


def down():
    # instances first (members before clusters)
    for inst in rds.describe_db_instances()["DBInstances"]:
        if is_spike(inst.get("TagList")) and inst["DBInstanceStatus"] != "deleting":
            log("deleting instance", inst["DBInstanceIdentifier"])
            try:
                rds.delete_db_instance(DBInstanceIdentifier=inst["DBInstanceIdentifier"],
                                       SkipFinalSnapshot=True, DeleteAutomatedBackups=True)
            except ClientError as e:
                log("  ", e)
    for _ in range(100):
        left = [i for i in rds.describe_db_instances()["DBInstances"] if is_spike(i.get("TagList"))]
        if not left:
            break
        log("waiting instances:", [(i["DBInstanceIdentifier"], i["DBInstanceStatus"]) for i in left])
        time.sleep(POLL)
        for inst in left:
            if inst["DBInstanceStatus"] not in ("deleting",):
                try:
                    rds.delete_db_instance(DBInstanceIdentifier=inst["DBInstanceIdentifier"],
                                           SkipFinalSnapshot=True, DeleteAutomatedBackups=True)
                except ClientError as e:
                    log("  retry delete:", e)
    for c in rds.describe_db_clusters()["DBClusters"]:
        if is_spike(c.get("TagList")) and c["Status"] != "deleting":
            log("deleting cluster", c["DBClusterIdentifier"])
            try:
                rds.delete_db_cluster(DBClusterIdentifier=c["DBClusterIdentifier"], SkipFinalSnapshot=True)
            except ClientError as e:
                log("  ", e)
    for _ in range(100):
        left = [c for c in rds.describe_db_clusters()["DBClusters"] if is_spike(c.get("TagList"))]
        if not left:
            break
        log("waiting clusters:", [(c["DBClusterIdentifier"], c["Status"]) for c in left])
        time.sleep(POLL)
    for s in rds.describe_db_snapshots(SnapshotType="manual")["DBSnapshots"]:
        if is_spike(s.get("TagList")):
            log("deleting snapshot", s["DBSnapshotIdentifier"])
            try:
                rds.delete_db_snapshot(DBSnapshotIdentifier=s["DBSnapshotIdentifier"])
            except ClientError as e:
                log("  ", e)
    for s in rds.describe_db_cluster_snapshots(SnapshotType="manual")["DBClusterSnapshots"]:
        if is_spike(s.get("TagList")):
            log("deleting cluster snapshot", s["DBClusterSnapshotIdentifier"])
            try:
                rds.delete_db_cluster_snapshot(DBClusterSnapshotIdentifier=s["DBClusterSnapshotIdentifier"])
            except ClientError as e:
                log("  ", e)
    try:
        sg = rds.describe_db_subnet_groups(DBSubnetGroupName=SUBNET_GROUP)["DBSubnetGroups"][0]
        arn = sg["DBSubnetGroupArn"]
        if is_spike(rds.list_tags_for_resource(ResourceName=arn)["TagList"]):
            rds.delete_db_subnet_group(DBSubnetGroupName=SUBNET_GROUP)
            log("deleted subnet group")
    except rds.exceptions.DBSubnetGroupNotFoundFault:
        pass
    except ClientError as e:
        log("subnet group:", e)
    remaining = leftovers()
    print("nothing left" if not remaining else f"REMAINING: {remaining}")


def leftovers():
    out = []
    out += [i["DBInstanceIdentifier"] for i in rds.describe_db_instances()["DBInstances"] if is_spike(i.get("TagList"))]
    out += [c["DBClusterIdentifier"] for c in rds.describe_db_clusters()["DBClusters"] if is_spike(c.get("TagList"))]
    out += [s["DBSnapshotIdentifier"] for s in rds.describe_db_snapshots()["DBSnapshots"] if is_spike(s.get("TagList"))]
    out += [s["DBClusterSnapshotIdentifier"] for s in rds.describe_db_cluster_snapshots()["DBClusterSnapshots"] if is_spike(s.get("TagList"))]
    return out


CMDS = {"up": up, "cancel-check": cancel_check, "restore-check": restore_check,
        "events": events, "iam-check": iam_check, "down": down}

if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in CMDS:
        sys.exit(__doc__)
    CMDS[sys.argv[1]]()

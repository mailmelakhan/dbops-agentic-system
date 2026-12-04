import copy

import pytest
from dbops_core.validate import InvalidRequest, restore_identifier, validate_cr

REGIONS = ("us-east-1", "us-west-2")
KEY = "dbops:demo"


def base(change_type="modify_tags"):
    cr = {
        "change_type": change_type, "risk_tier": {"modify_tags": "LOW", "restore_test": "MEDIUM",
                                                  "modify_instance_class": "HIGH", "create_snapshot": "LOW",
                                                  "delete_snapshot": "LOW"}[change_type],
        "database": {"identifier": "prod-orders-db", "kind": "instance", "engine": "postgres",
                     "region": "us-east-1"},
        "params": {}, "diff": [{"field": "tag:owner", "before": "a", "after": "b"}],
    }
    if change_type == "restore_test":
        cr["params"] = {"source_snapshot": "snap-1", "temporary_identifier": "restoretest-x-202612031000",
                        "instance_class": "db.t3.micro"}
        cr["diff"] = []
    if change_type == "modify_instance_class":
        cr["params"] = {"from_class": "db.t3.medium", "to_class": "db.t3.large"}
        cr["diff"] = [{"field": "instance_class", "before": "db.t3.medium", "after": "db.t3.large"}]
    if change_type == "create_snapshot":
        cr["params"] = {"snapshot_identifier": "snap-ok"}
        cr["diff"] = []
    return cr


def mutate(change_type, fn):
    cr = base(change_type)
    fn(cr)
    return cr


@pytest.mark.parametrize("cr,field", [
    (mutate("restore_test", lambda c: c["params"].update(temporary_identifier="tmp-x")),
     "params.temporary_identifier"),
    (mutate("modify_tags", lambda c: c["database"].update(region="eu-west-9")), "database.region"),
    (mutate("restore_test", lambda c: c["params"].update(instance_class="db.r6g")), "params.instance_class"),
    (mutate("modify_tags", lambda c: c["diff"].append({"field": "tag:dbops:demo", "before": "true",
                                                       "after": "false"})), "diff[1].field"),
    (mutate("modify_tags", lambda c: c["database"].update(identifier="a--b")), "database.identifier"),
    (mutate("modify_tags", lambda c: c["database"].update(identifier="a" * 64)), "database.identifier"),
    (mutate("modify_tags", lambda c: c["database"].update(identifier="abc-")), "database.identifier"),
    (mutate("modify_instance_class", lambda c: c.update(risk_tier="LOW")), "risk_tier"),
    (mutate("modify_tags", lambda c: c.update(change_type="drop_db")), "change_type"),
    (mutate("modify_tags", lambda c: c["diff"][0].update(after="x" * 257)), "diff[0].after"),
    (mutate("modify_tags", lambda c: c["diff"][0].update(field="tag:" + "k" * 129)), "diff[0].field"),
    (mutate("create_snapshot", lambda c: c["params"].update(snapshot_identifier="1bad")),
     "params.snapshot_identifier"),
    (mutate("modify_instance_class", lambda c: c["params"].update(to_class="large")), "params.to_class"),
    (mutate("create_snapshot", lambda c: c["params"].update(**{"dbops:demo": "false"})), "params.dbops:demo"),
])
def test_validate_rejects(cr, field):
    with pytest.raises(InvalidRequest) as exc:
        validate_cr(cr, regions=REGIONS, scope_tag_key=KEY)
    assert exc.value.field == field


@pytest.mark.parametrize("ct", ["modify_tags", "create_snapshot", "restore_test", "modify_instance_class"])
def test_validate_accepts_good(ct):
    validate_cr(copy.deepcopy(base(ct)), regions=REGIONS, scope_tag_key=KEY)


def test_restore_identifier_fits_63():
    out = restore_identifier("a" * 63, "202612031000")
    assert len(out) == 63 and out.startswith("restoretest-") and out.endswith("-202612031000")
    short = restore_identifier("db1", "202612031000")
    assert short == "restoretest-db1-202612031000"


def test_restore_identifier_no_hyphen_before_stamp():
    source = "a" * 37 + "-" + "b" * 20  # truncation lands right after the hyphen
    out = restore_identifier(source, "202612031000")
    assert out == "restoretest-" + "a" * 37 + "-202612031000"

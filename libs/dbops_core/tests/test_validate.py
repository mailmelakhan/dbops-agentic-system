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
        "params": {"before": {"owner": "a", "dbops:demo": "true"}, "after": {"owner": "b", "dbops:demo": "true"}},
        "diff": [{"field": "tag:owner", "before": "a", "after": "b"}],
    }
    if change_type == "restore_test":
        cr["params"] = {"source_snapshot": "snap-1", "temporary_identifier": "restoretest-x-202612031000",
                        "instance_class": "db.t3.micro"}
        cr["diff"] = []
    if change_type == "modify_instance_class":
        cr["params"] = {"from_class": "db.t3.medium", "to_class": "db.t3.large"}
        cr["diff"] = [{"field": "instance_class", "before": "db.t3.medium", "after": "db.t3.large"}]
    if change_type == "create_snapshot":
        cr["params"] = {"snapshot_identifier": "dbops-snap-ok", "snapshot_kind": "instance"}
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


def _fail(cr, field):
    with pytest.raises(InvalidRequest) as exc:
        validate_cr(cr, regions=REGIONS, scope_tag_key=KEY)
    assert exc.value.field == field


@pytest.mark.parametrize("snap", ["snap-1", "rds:prod-orders-db-2026-12-03-04-05", "a" * 255])
def test_source_snapshot_accepts_identifiers_and_automated(snap):
    cr = base("restore_test")
    cr["params"]["source_snapshot"] = snap
    validate_cr(cr, regions=REGIONS, scope_tag_key=KEY)


@pytest.mark.parametrize("snap", ["arn:aws:rds:us-east-1:123:snapshot:x", "rds:", "rds:a--b", "x y", "a" * 256,
                                  "rds:rds:x", "1abc", "snap-1\n", 5])
def test_source_snapshot_rejects(snap):
    cr = base("restore_test")
    cr["params"]["source_snapshot"] = snap
    _fail(cr, "params.source_snapshot")


@pytest.mark.parametrize("fn,field", [
    (lambda c: c["diff"].append({"field": "snapshot", "before": None, "after": "x"}), "diff[1].field"),
    (lambda c: c.update(diff=[]), "diff"),
    (lambda c: c["params"].update(extra="x"), "params.extra"),
    (lambda c: c["params"].update(before={"k": 1}), "params.before.k"),
    (lambda c: c["params"].update(after=["a"]), "params.after"),
    (lambda c: c["params"].update(before={"": "x"}), "params.before."),
    (lambda c: c["params"].update(after={"k": "v" * 257}), "params.after.k"),
    (lambda c: c["params"].update(after={"owner": "b", "dbops:demo": "false"}), "params.after.dbops:demo"),
    (lambda c: c["params"].pop("after"), "params.after"),
])
def test_modify_tags_shape(fn, field):
    cr = base("modify_tags")
    fn(cr)
    _fail(cr, field)


@pytest.mark.parametrize("ct,fn,field", [
    ("create_snapshot", lambda c: c["params"].update(snapshot_kind="server"), "params.snapshot_kind"),
    ("create_snapshot", lambda c: c["params"].pop("snapshot_kind"), "params.snapshot_kind"),
    ("create_snapshot", lambda c: c["params"].update(tags={"Key": "x"}), "params.tags"),
    ("create_snapshot", lambda c: c["params"].update(snapshot_identifier="a" * 256), "params.snapshot_identifier"),
    ("create_snapshot", lambda c: c["params"].update(tags=[{"Key": KEY}]), "params.tags"),
    ("restore_test", lambda c: c["params"].update(remove=[KEY]), "params.remove"),
    ("modify_instance_class", lambda c: c["params"].update(cluster_identifier="a--b"), "params.cluster_identifier"),
    ("modify_instance_class", lambda c: c["params"].update(cluster_identifier=5), "params.cluster_identifier"),
    ("modify_instance_class", lambda c: c["params"].pop("to_class"), "params.to_class"),
])
def test_params_whitelist(ct, fn, field):
    cr = base(ct)
    fn(cr)
    _fail(cr, field)


def test_whitelisted_optional_params_accepted():
    cr = base("modify_instance_class")
    cr["params"]["cluster_identifier"] = "prod-aurora"
    validate_cr(cr, regions=REGIONS, scope_tag_key=KEY)
    cr = base("create_snapshot")
    cr["params"] = {"snapshot_identifier": "dbops-snap-ok"}  # rollback-style delete_snapshot has no kind
    cr["change_type"] = "delete_snapshot"
    validate_cr(cr, regions=REGIONS, scope_tag_key=KEY)
    cr["params"]["snapshot_kind"] = "cluster"
    cr["database"]["kind"] = "cluster"
    validate_cr(cr, regions=REGIONS, scope_tag_key=KEY)


@pytest.mark.parametrize("fn,field", [
    (lambda c: c["database"].update(identifier="db\n"), "database.identifier"),
    (lambda c: c["params"].update(instance_class="db.t3.micro\n"), "params.instance_class"),
    (lambda c: c["params"].update(temporary_identifier="restoretest-x\n"), "params.temporary_identifier"),
])
def test_trailing_newline_rejected(fn, field):
    cr = base("restore_test")
    fn(cr)
    _fail(cr, field)


@pytest.mark.parametrize("fn,field", [
    (lambda c: c.pop("params"), "params"),
    (lambda c: c.pop("diff"), "diff"),
    (lambda c: c.pop("database"), "database"),
    (lambda c: c.update(params=[]), "params"),
    (lambda c: c.update(params=None), "params"),
    (lambda c: c.update(database="x"), "database"),
    (lambda c: c.update(diff={"field": "x"}), "diff"),
    (lambda c: c.update(diff=["x"]), "diff[0]"),
    (lambda c: c.update(diff=[{"before": 1}]), "diff[0].field"),
    (lambda c: c.update(diff=[{"field": 5, "before": 1, "after": 2}]), "diff[0].field"),
    (lambda c: c["database"].pop("identifier"), "database.identifier"),
    (lambda c: c.pop("risk_tier"), "risk_tier"),
])
def test_malformed_shapes_raise_invalid_request(fn, field):
    cr = base("modify_tags")
    fn(cr)
    _fail(cr, field)


def test_non_dict_cr_and_missing_change_type():
    _fail({}, "change_type")
    with pytest.raises(InvalidRequest):
        validate_cr("x", regions=REGIONS, scope_tag_key=KEY)


def _tags_cr(before, after, diff):
    cr = base("modify_tags")
    cr["params"] = {"before": before, "after": after}
    cr["diff"] = diff
    return cr


@pytest.mark.parametrize("diff", [
    [],  # missing
    [{"field": "tag:owner", "before": "a", "after": "b"}, {"field": "tag:env", "before": None, "after": "x"}],  # extra
    [{"field": "tag:owner", "before": "a", "after": "c"}],  # different value
    [{"field": "tag:owner", "before": "z", "after": "b"}],  # different before
    [{"field": "tag:other", "before": "a", "after": "b"}],  # different key
    [{"field": "tag:owner", "before": "a", "after": "b"}, {"field": "tag:owner", "before": "a", "after": "b"}],
])
def test_modify_tags_diff_must_match_params(diff):
    cr = _tags_cr({"owner": "a", "dbops:demo": "true"}, {"owner": "b", "dbops:demo": "true"}, diff)
    with pytest.raises(InvalidRequest) as exc:
        validate_cr(cr, regions=REGIONS, scope_tag_key=KEY)
    assert exc.value.field == "diff"


def test_modify_tags_diff_matches_params_any_order_added_and_removed():
    cr = _tags_cr({"a": "1", "gone": "x", "same": "s"}, {"a": "2", "new": "n", "same": "s"}, [
        {"field": "tag:new", "before": None, "after": "n"},
        {"field": "tag:gone", "before": "x", "after": None},
        {"field": "tag:a", "before": "1", "after": "2"}])
    validate_cr(cr, regions=REGIONS, scope_tag_key=KEY)


@pytest.mark.parametrize("bad", [[], {}, 5, None])
def test_non_str_change_type_is_invalid_request(bad):
    cr = base("modify_tags")
    cr["change_type"] = bad
    with pytest.raises(InvalidRequest) as exc:
        validate_cr(cr, regions=REGIONS, scope_tag_key=KEY)
    assert exc.value.field == "change_type"


@pytest.mark.parametrize("kind", [[], {}, None, "Instance", "database", 5])
def test_database_kind_must_be_instance_or_cluster(kind):
    cr = base("modify_tags")
    cr["database"]["kind"] = kind
    with pytest.raises(InvalidRequest) as exc:
        validate_cr(cr, regions=REGIONS, scope_tag_key=KEY)
    assert exc.value.field == "database.kind"


def test_database_kind_missing_is_invalid():
    cr = base("modify_tags")
    del cr["database"]["kind"]
    with pytest.raises(InvalidRequest) as exc:
        validate_cr(cr, regions=REGIONS, scope_tag_key=KEY)
    assert exc.value.field == "database.kind"


@pytest.mark.parametrize("change_type,params", [
    ("create_snapshot", {"snapshot_identifier": "dbops-snap-ok", "snapshot_kind": "cluster"}),
    ("delete_snapshot", {"snapshot_identifier": "dbops-snap-ok", "snapshot_kind": "cluster"}),
])
def test_snapshot_kind_must_equal_database_kind(change_type, params):
    cr = base("create_snapshot")
    cr["change_type"] = change_type
    cr["params"] = params  # database.kind is "instance"
    with pytest.raises(InvalidRequest) as exc:
        validate_cr(cr, regions=REGIONS, scope_tag_key=KEY)
    assert exc.value.field == "params.snapshot_kind"


def test_delete_snapshot_without_snapshot_kind_is_fine():
    cr = base("create_snapshot")
    cr["change_type"] = "delete_snapshot"
    cr["params"] = {"snapshot_identifier": "dbops-snap-ok"}
    validate_cr(cr, regions=REGIONS, scope_tag_key=KEY)


@pytest.mark.parametrize("change_type", ["create_snapshot", "delete_snapshot"])
@pytest.mark.parametrize("name", ["snap-ok", "pg-1-dbops-202611201005", "dbops", "pre-cr-0001-202611201005"])
def test_snapshot_identifier_needs_dbops_prefix(change_type, name):
    """The executor's IAM policy only creates, tags, deletes and restores-from-own snapshots named dbops-*."""
    cr = base("create_snapshot")
    cr["change_type"] = change_type
    cr["params"] = {"snapshot_identifier": name, "snapshot_kind": "instance"}
    with pytest.raises(InvalidRequest) as exc:
        validate_cr(cr, regions=REGIONS, scope_tag_key=KEY)
    assert exc.value.field == "params.snapshot_identifier"
    assert "dbops-" in exc.value.message

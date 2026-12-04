"""modify_tags (spec 7.4): add or change, then remove, then verify the tag set equals params.after."""

from executor.checks import _arn
from executor.engine import Done, Failed, StepContext, StepPlan
from executor.steps.registry import register


def request_id(resp: dict) -> str:
    return (resp.get("ResponseMetadata") or {}).get("RequestId") or "unknown"


def _current(ctx: StepContext) -> tuple[str, dict[str, str]] | Failed:
    db = ctx.cr["database"]
    read = ctx.view.cluster if db["kind"] == "cluster" else ctx.view.instance
    item = read(db["region"], db["identifier"])
    if item is None:
        return Failed(f"{db['identifier']} no longer exists", "not_found")
    arn = _arn(item)
    return arn, ctx.view.tags(db["region"], arn)


def diff_keys(ctx: StepContext) -> tuple[dict[str, str], list[str]]:
    """(added or changed, removed): only keys whose value differs; never the scope tag key."""
    before, after = ctx.cr["params"]["before"], ctx.cr["params"]["after"]
    scope = ctx.settings.scope_tag_key
    put = {k: v for k, v in after.items() if before.get(k) != v and k != scope}
    drop = sorted(k for k in before if k not in after and k != scope)
    return put, drop


class ApplyTags:
    name = "applying"
    writes = True

    def begin(self, ctx: StepContext):
        found = _current(ctx)
        if isinstance(found, Failed):
            return found
        arn, _ = found
        put, drop = diff_keys(ctx)
        if put:
            resp = ctx.rds.add_tags_to_resource(
                ResourceName=arn, Tags=[{"Key": k, "Value": v} for k, v in sorted(put.items())])
            ctx.audit_write("AddTagsToResource", arn, request_id(resp))
        if drop:
            resp = ctx.rds.remove_tags_from_resource(ResourceName=arn, TagKeys=drop)
            ctx.audit_write("RemoveTagsFromResource", arn, request_id(resp))
        return None

    def poll(self, ctx: StepContext):
        return Done()


class VerifyTags:
    name = "done"
    writes = False

    def begin(self, ctx: StepContext):
        return None

    def poll(self, ctx: StepContext):
        found = _current(ctx)
        if isinstance(found, Failed):
            return found
        _, tags = found
        scope = ctx.settings.scope_tag_key
        have = {k: v for k, v in tags.items() if not k.startswith("aws:") and k != scope}
        want = {k: v for k, v in ctx.cr["params"]["after"].items() if k != scope}
        if have != want:
            wrong = sorted(k for k in set(have) | set(want) if have.get(k) != want.get(k))
            outside = sorted(set(wrong) - set(ctx.cr["params"]["before"]) - set(want))
            note = (f"The tag set changed outside DB Ops (unexpected keys: {', '.join(outside)})" if outside
                    else "The tags don't match what was requested after the change")
            return Failed(f"{note} (differs on: {', '.join(wrong)})", "verify_failed")
        return Done({"message": f"Tags on {ctx.cr['database']['identifier']} now match the request"})


register("modify_tags", "execute", lambda cr: StepPlan(steps=[ApplyTags(), VerifyTags()]))

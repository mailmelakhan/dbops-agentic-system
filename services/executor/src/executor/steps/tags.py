"""modify_tags (spec 7.4): add or change, then remove, then verify the diff's keys now have their after values."""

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
        put, drop = diff_keys(ctx)
        wrong = sorted([k for k, v in put.items() if tags.get(k) != v] + [k for k in drop if k in tags])
        if wrong:
            return Failed(f"The tags don't match what was requested after the change (differs on: "
                          f"{', '.join(wrong)})", "verify_failed")
        message = f"Tags on {ctx.cr['database']['identifier']} now match the request"
        # Spec 7.3: tags outside the diff may differ (e.g. a rollback after someone else's tag change). Report them.
        scope = ctx.settings.scope_tag_key
        changed = set(put) | set(drop) | {scope}
        have = {k: v for k, v in tags.items() if not k.startswith("aws:") and k not in changed}
        want = {k: v for k, v in ctx.cr["params"]["after"].items() if k not in changed}
        others = sorted(k for k in set(have) | set(want) if have.get(k) != want.get(k))
        if others:
            message += (f". Tags outside this change differ from the request (changed outside DB Ops): "
                        f"{', '.join(others)}")
        return Done({"message": message})

register("modify_tags", "execute", lambda cr: StepPlan(steps=[ApplyTags(), VerifyTags()]))

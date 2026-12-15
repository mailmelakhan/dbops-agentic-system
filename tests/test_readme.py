"""The README's deployment section stays in step with the code: every context key and every script it names."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text()


def test_every_context_key_is_documented():
    from dbops_infra.context import CONTEXT_KEYS

    missing = [k for k in (*CONTEXT_KEYS, "skipNetworkChecks") if f"`{k}`" not in README]
    assert not missing, f"README.md does not mention: {missing}"


def test_scripts_named_in_readme_exist():
    names = set(re.findall(r"(?<![\w/])((?:infra/)?scripts/[\w.-]+\.sh)\b", README))
    assert names, "README names no scripts"
    missing = sorted(n for n in names if not (ROOT / n).is_file())
    assert not missing, f"README names scripts that do not exist: {missing}"


def test_deploy_stacks_are_named():
    for stack in ("DbOpsEcr", "DbOpsData", "DbOpsAuth", "DbOpsApp", "DbOpsPipeline"):
        assert stack in README


def _section(heading: str) -> str:
    start = README.index(heading)
    end = README.find("\n### ", start + len(heading))
    return README[start:end if end != -1 else None]


def test_first_deploy_checklist_covers_waf_sign_in_and_pipeline_self_update():
    """Final review items 1 and 8: the WAF must not 403 the sign-in callback, and a pipeline run that changes
    DbOpsPipeline itself must still reach Smoke."""
    checklist = _section("### First-deploy checklist")
    assert "no WAF 403" in checklist and "sampled requests" in checklist
    assert "DbOpsPipeline" in checklist and "Smoke" in checklist


def test_readme_recommends_branch_protection_on_main():
    """Build reuses an image already pushed under the run's commit SHA, so main must not be force-pushed."""
    text = README.lower()
    assert "branch protection" in text and "force-push" in text


def test_readme_links_the_adding_a_change_type_checklist():
    assert "(docs/adding-a-change-type.md)" in README
    assert (ROOT / "docs" / "adding-a-change-type.md").is_file()


def test_readme_says_the_executor_restarts_instances():
    assert "instance resizes and restarts" in " ".join(_section("## Executor").split())


def test_every_scope_value_statement_is_named_where_the_scope_tag_change_is_described():
    """Changing the scope value means editing every StringEquals scope condition: the README must list them all."""
    import json

    policy = json.loads((ROOT / "services" / "executor" / "iam-policy.json").read_text())
    sids = [s["Sid"] for s in policy["Statement"]
            if "aws:ResourceTag/dbops:managed" in (s.get("Condition") or {}).get("StringEquals", {})]
    start = README.index("**Changing the scope tag in the policy.**")
    text = README[start:README.index("**Do not change**", start)]
    missing = [sid for sid in sids if f"`{sid}`" not in text]
    assert not missing, f"README's scope-tag steps don't name: {missing}"

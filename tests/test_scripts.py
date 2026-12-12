"""Operator scripts: syntax, usage, and username validation (neither may reach aws/psql on bad input)."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
NAMES = ["bootstrap-admin.sh", "revoke-user.sh"]


def _run(name: str, args: list[str], tmp_path: Path, extra_env: dict[str, str] | None = None):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / "calls.log"
    for tool in ("aws", "psql"):
        fake = bindir / tool
        fake.write_text(f'#!/bin/sh\necho "{tool} $*" >> "{log}"\n'
                        f'for op in $FAIL_OP; do [ "$2" = "$op" ] && exit 255; done\nexit 0\n')
        fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", **(extra_env or {})}
    proc = subprocess.run(["bash", str(SCRIPTS / name), *args], capture_output=True, text=True, env=env, check=False)
    return proc, (log.read_text() if log.exists() else "")


@pytest.mark.parametrize("name", NAMES)
def test_syntax(name):
    assert subprocess.run(["bash", "-n", str(SCRIPTS / name)], check=False).returncode == 0


@pytest.mark.parametrize("name", NAMES)
def test_usage_without_args(name, tmp_path):
    proc, calls = _run(name, [], tmp_path)
    assert proc.returncode == 2
    assert "usage" in (proc.stdout + proc.stderr).lower()
    assert calls == ""


@pytest.mark.parametrize("name,extra", [("bootstrap-admin.sh", ["a@b.c"]), ("revoke-user.sh", [])])
@pytest.mark.parametrize("bad", ["ab", "Bad", "x; drop table t", "a" * 33, "o'brien", "-rf", "-abc"])
def test_invalid_username_rejected(name, extra, bad, tmp_path):
    env = {"COGNITO_USER_POOL_ID": "eu-west-1_x", "DATABASE_URL": "postgresql://x/y"}
    proc, calls = _run(name, [bad, *extra], tmp_path, env)
    assert proc.returncode != 0
    assert calls == ""


def test_bootstrap_calls_aws_in_order(tmp_path):
    proc, calls = _run("bootstrap-admin.sh", ["root.admin", "a@b.c"], tmp_path, {"COGNITO_USER_POOL_ID": "pool1", "FAIL_OP": "admin-get-user"})
    assert proc.returncode == 0, proc.stderr
    lines = calls.splitlines()
    assert "admin-get-user" in lines[0]
    assert "admin-create-user" in lines[1] and "pool1" in lines[1] and "a@b.c" in lines[1]
    assert "admin-add-user-to-group" in lines[2] and "PRIVILEGED" in lines[2]


def test_bootstrap_requires_pool_id(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "COGNITO_USER_POOL_ID"}
    bindir = tmp_path / "bin"
    bindir.mkdir()
    proc = subprocess.run(["bash", str(SCRIPTS / "bootstrap-admin.sh"), "root.admin", "a@b.c"],
                          capture_output=True, text=True, env=env, check=False)
    assert proc.returncode != 0


def test_revoke_passes_username_as_psql_variable(tmp_path):
    proc, calls = _run("revoke-user.sh", ["lakhan"], tmp_path, {"DATABASE_URL": "postgresql://x/y"})
    assert proc.returncode == 0, proc.stderr
    assert "username=lakhan" in calls


def test_bootstrap_group_failure_prints_recovery(tmp_path):
    proc, calls = _run("bootstrap-admin.sh", ["root.admin", "a@b.c"], tmp_path,
                       {"COGNITO_USER_POOL_ID": "pool1", "FAIL_OP": "admin-get-user admin-add-user-to-group"})
    assert proc.returncode != 0
    assert ("aws cognito-idp admin-add-user-to-group --user-pool-id pool1 --username root.admin "
            "--group-name PRIVILEGED") in proc.stderr
    assert "admin-create-user" in calls


def test_bootstrap_rerun_skips_create_for_existing_user(tmp_path):
    # admin-get-user succeeds with the default fake, i.e. the user exists
    proc, calls = _run("bootstrap-admin.sh", ["root.admin", "a@b.c"], tmp_path, {"COGNITO_USER_POOL_ID": "pool1"})
    assert proc.returncode == 0, proc.stderr
    assert "admin-create-user" not in calls
    assert "admin-add-user-to-group" in calls

"""The startup check that stops a misconfigured cognito-mode frontend before Streamlit starts (spec §5.1)."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from dbops_frontend.preflight import main

COGNITO = {"AUTH_MODE": "cognito", "COGNITO_USER_POOL_ID": "eu-west-1_P", "COGNITO_APP_CLIENT_ID": "c",
           "COGNITO_REGION": "eu-west-1"}


@pytest.mark.parametrize("missing", ["COGNITO_USER_POOL_ID", "COGNITO_APP_CLIENT_ID", "COGNITO_REGION"])
def test_cognito_missing_variable_fails_naming_it(missing, capsys):
    env = {k: v for k, v in COGNITO.items() if k != missing}
    assert main(env) == 1
    assert missing in capsys.readouterr().err


def test_cognito_complete_passes():
    assert main(COGNITO) == 0


def test_local_mode_passes_without_cognito_values():
    assert main({}) == 0
    assert main({"AUTH_MODE": "local"}) == 0


def test_bad_auth_mode_fails(capsys):
    assert main({"AUTH_MODE": "cognto"}) == 1
    assert "AUTH_MODE" in capsys.readouterr().err


def test_module_exit_code():
    base = {k: v for k, v in os.environ.items() if not k.startswith(("AUTH_MODE", "COGNITO_"))}
    run = [sys.executable, "-m", "dbops_frontend.preflight"]
    bad = subprocess.run(run, check=False, env={**base, "AUTH_MODE": "cognito", "COGNITO_REGION": "eu-west-1"},
                         capture_output=True, text=True)
    assert bad.returncode == 1 and "COGNITO_USER_POOL_ID" in bad.stderr
    assert subprocess.run(run, check=False, env=base, capture_output=True).returncode == 0


def test_dockerfile_runs_preflight_before_streamlit():
    dockerfile = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text()
    cmd = next(line for line in dockerfile.splitlines() if line.startswith("CMD"))
    assert cmd.index("python -m dbops_frontend.preflight &&") < cmd.index("exec streamlit run app.py")

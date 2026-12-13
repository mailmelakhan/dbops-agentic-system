"""dbops-core's dependency floors (final review item 5): PyJWT below 2.10.1 has CVE-2024-53861."""

from __future__ import annotations

import tomllib
from pathlib import Path

from packaging.requirements import Requirement

PYPROJECT = Path(__file__).parents[1] / "pyproject.toml"


def test_pyjwt_floor_excludes_vulnerable_releases():
    deps = [Requirement(d) for d in tomllib.loads(PYPROJECT.read_text())["project"]["dependencies"]]
    (pyjwt,) = [r for r in deps if r.name.lower() == "pyjwt"]
    assert "crypto" in pyjwt.extras
    assert not pyjwt.specifier.contains("2.10.0")
    assert not pyjwt.specifier.contains("2.14.9")
    assert pyjwt.specifier.contains("2.15.1")  # the locked version

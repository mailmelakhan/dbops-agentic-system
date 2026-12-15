"""Agent evals for agent-api. Run with `python -m evals.run` from services/agent_api."""

import sys
from pathlib import Path

# The CLI runs outside pytest, whose root pythonpath otherwise provides the test fakes (`fakes`, `dbops_core_testing`).
_REPO = Path(__file__).resolve().parents[3]
for _p in (_REPO / "libs" / "dbops_core" / "tests", _REPO / "services" / "agent_api" / "tests"):
    if str(_p) not in sys.path:
        sys.path.append(str(_p))

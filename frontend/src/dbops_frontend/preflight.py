"""Startup check, run before Streamlit (spec §5.1): a frontend in cognito mode without the COGNITO_* values must not
start, so the container exits and ECS's health check and circuit breaker catch it. app.py runs per session, too late.

    python -m dbops_frontend.preflight && exec streamlit run app.py ...
"""

import os
import sys
from collections.abc import Mapping

from dbops_core.auth import AuthConfig


def main(env: Mapping[str, str] | None = None) -> int:
    try:
        cfg = AuthConfig.from_env(os.environ if env is None else env)
    except RuntimeError as exc:  # names the bad AUTH_MODE or the missing variable
        print(f"dbops-frontend: refusing to start: {exc}", file=sys.stderr)
        return 1
    print(f"dbops-frontend: AUTH_MODE={cfg.mode}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())

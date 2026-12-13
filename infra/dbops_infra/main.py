"""Entry point behind infra/app.py: parse context, run the network checks, build the stacks, synthesize.

No App-level ``Tags.of(app).add(...)``: a tag on the app would land on DB Ops' own database, which must never carry
``dbops:managed``.
"""

from __future__ import annotations

import sys
from typing import Any

import aws_cdk as cdk
from aws_cdk import cx_api

from .checks import NetworkCheckError, run_network_checks
from .context import DbOpsContext
from .data_stack import DbOpsData
from .ecr_stack import DbOpsEcr

SKIP_FLAG = "--skip-network-checks"
SKIP_CONTEXT = "skipNetworkChecks"


def build_stacks(app: cdk.App, ctx: DbOpsContext) -> dict[str, cdk.Stack]:
    ecr = DbOpsEcr(app, "DbOpsEcr", env=ctx.env)
    data = DbOpsData(app, "DbOpsData", ctx=ctx)
    return {"ecr": ecr, "data": data}


def _skip_checks(argv: list[str], app: cdk.App) -> bool:
    return SKIP_FLAG in argv or str(app.node.try_get_context(SKIP_CONTEXT)).strip().lower() == "true"


def main(argv: list[str] | None = None, *, app: cdk.App | None = None, ec2_client: Any = None) -> cx_api.CloudAssembly:
    argv = sys.argv[1:] if argv is None else argv
    app = app or cdk.App()
    try:
        ctx = DbOpsContext.from_app(app)
        if not _skip_checks(argv, app):
            run_network_checks(ctx, ec2_client=ec2_client)
    except (ValueError, NetworkCheckError) as exc:
        print(f"DB Ops CDK app: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    build_stacks(app, ctx)
    return app.synth()

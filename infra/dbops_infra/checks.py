"""Pre-synth network checks that need the live route tables (spec §5.0 and §5.0.1).

``main.py`` runs them before synth unless ``--skip-network-checks`` or ``-c skipNetworkChecks=true`` is given. The
EC2 client is injected so tests pass a stub; only ``describe_subnets`` and ``describe_route_tables`` are called.
"""

from __future__ import annotations

from typing import Any

from .context import DbOpsContext

MIN_AZS = 2
DEFAULT_ROUTE = "0.0.0.0/0"


class NetworkCheckError(Exception):
    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("Network checks failed:\n  - " + "\n  - ".join(problems))


def _paged(call, key: str, **kwargs) -> list[dict]:
    items: list[dict] = []
    while True:
        page = call(**kwargs)
        items.extend(page.get(key, []))
        token = page.get("NextToken")
        if not token:
            return items
        kwargs["NextToken"] = token


def _default_route_targets(route_table: dict) -> list[dict]:
    return [
        r for r in route_table.get("Routes", [])
        if r.get("DestinationCidrBlock") == DEFAULT_ROUTE and r.get("State", "active") == "active"
    ]


def _has_igw_route(route_table: dict) -> bool:
    return any(str(r.get("GatewayId", "")).startswith("igw-") for r in _default_route_targets(route_table))


def _has_nat_route(route_table: dict) -> bool:
    return any(r.get("NatGatewayId") for r in _default_route_targets(route_table))


def check_network(ec2_client: Any, ctx: DbOpsContext) -> list[str]:
    """Return every problem found (an empty list means the network is fit for DB Ops)."""
    vpc_filter = [{"Name": "vpc-id", "Values": [ctx.vpc_id]}]
    subnets = _paged(ec2_client.describe_subnets, "Subnets", Filters=vpc_filter)
    route_tables = _paged(ec2_client.describe_route_tables, "RouteTables", Filters=vpc_filter)

    az_of = {s["SubnetId"]: s["AvailabilityZone"] for s in subnets}
    table_of: dict[str, dict] = {}
    main_table: dict | None = None
    for rt in route_tables:
        for assoc in rt.get("Associations", []):
            if assoc.get("Main"):
                main_table = rt
            elif assoc.get("SubnetId"):
                table_of[assoc["SubnetId"]] = rt

    problems: list[str] = []
    lists = (
        ("publicSubnetIds", ctx.public_subnet_ids, _has_igw_route, "an internet gateway"),
        ("appSubnetIds", ctx.app_subnet_ids, _has_nat_route, "a NAT gateway"),
        ("dbSubnetIds", ctx.db_subnet_ids, None, None),
    )
    for key, ids, has_route, target in lists:
        known = [sid for sid in ids if sid in az_of]
        for sid in ids:
            if sid not in az_of:
                problems.append(f"{key}: subnet {sid} is not in VPC {ctx.vpc_id}")
        azs = sorted({az_of[sid] for sid in known})
        if len(azs) < MIN_AZS:
            zone_word = "availability zone" if len(azs) == 1 else "availability zones"
            problems.append(
                f"{key}: subnets span {len(azs)} {zone_word} ({', '.join(azs) or 'none'}); "
                f"at least {MIN_AZS} are required"
            )
        if has_route is None:
            continue
        for sid in known:
            rt = table_of.get(sid, main_table)
            if rt is None:
                problems.append(f"{key}: subnet {sid} has no route table")
            elif not has_route(rt):
                problems.append(
                    f"{key}: subnet {sid} (route table {rt['RouteTableId']}) has no {DEFAULT_ROUTE} route to {target}"
                )
    return problems


def run_network_checks(ctx: DbOpsContext, ec2_client: Any | None = None) -> None:
    """Raise ``NetworkCheckError`` listing every problem. Builds a real boto3 client only when none is injected."""
    if ec2_client is None:
        import boto3

        ec2_client = boto3.client("ec2", region_name=ctx.region)
    problems = check_network(ec2_client, ctx)
    if problems:
        raise NetworkCheckError(problems)

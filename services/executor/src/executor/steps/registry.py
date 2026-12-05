"""Which steps run for a (change type, job kind). Tasks 10-12 register their plans here."""

from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from executor.engine import StepPlan

PLANS: dict[tuple[str, str], Callable[[dict], "StepPlan"]] = {}


class NoPlan(LookupError):
    """Nothing is registered for this change type and job kind."""


def register(change_type: str, job_kind: str, build: Callable[[dict], "StepPlan"]) -> None:
    PLANS[(change_type, job_kind)] = build


def plan_for(cr: dict, job_kind: str) -> "StepPlan":
    build = PLANS.get((cr.get("change_type"), job_kind))
    if build is None:
        raise NoPlan(f"DB Ops can't run {cr.get('change_type')} changes yet")
    return build(cr)

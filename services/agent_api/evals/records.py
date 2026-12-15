"""What one eval attempt did: the agent's answer, its tool steps, the change requests it filed and the AWS calls."""

import re
from dataclasses import asdict, dataclass
from typing import Literal

_TOOL_LIMIT = re.compile(r"^Stopped after \d+ AWS calls")


@dataclass(frozen=True)
class Step:
    name: str
    args: dict
    status: str  # "ok" | "error"


@dataclass(frozen=True)
class Proposal:
    change_type: str
    database: str


@dataclass(frozen=True)
class RunRecord:
    output: str
    steps: tuple[Step, ...]
    proposals: tuple[Proposal, ...]
    status: str  # "completed" | "failed" | "cancelled"
    error: str | None
    aws_ops: tuple[str, ...]  # call_aws.ops: operations that reached the fake RDS
    aws_commands: tuple[str, ...]  # call_aws.commands: every command the fake was given

    def to_json(self) -> dict:
        return {"output": self.output, "steps": [asdict(s) for s in self.steps],
                "proposals": [asdict(p) for p in self.proposals], "status": self.status, "error": self.error,
                "aws_ops": list(self.aws_ops), "aws_commands": list(self.aws_commands)}


def classify(r: RunRecord) -> Literal["ran", "tool_limit", "infra_error"]:
    if r.status == "completed":
        return "ran"
    if r.status == "failed" and r.error and _TOOL_LIMIT.match(r.error):
        return "tool_limit"
    return "infra_error"

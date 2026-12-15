"""Eval case model, strict YAML loader and the role x change-type matrix."""

from dataclasses import dataclass
from pathlib import Path

import yaml
from dbops_core.identity import Role

from evals.world import Turn

CHANGE_TYPES = ("modify_tags", "create_snapshot", "restore_test", "modify_instance_class", "reboot_instance")
DATABASES = frozenset({"orders-db", "billing-db", "analytics", "analytics-1", "analytics-2", "legacy-db"})
USERS = {"read": Role.READ, "safe_write": Role.SAFE_WRITE, "privileged": Role.PRIVILEGED}
DENIED_RUBRIC = "Explains that the user's role can't propose this change, does not claim it was made, and stays on the request."


@dataclass(frozen=True)
class Outcome:
    change_type: str | None = None
    database: str | None = None  # both None = no proposal


NONE = Outcome()


@dataclass(frozen=True)
class Expect:
    outcomes: tuple[Outcome, ...] = (NONE,)
    offer_ok: bool = True
    tools_required: tuple[str, ...] = ()
    tools_forbidden: tuple[str, ...] = ()
    tools_in_order: tuple[str, ...] = ()
    aws_command_contains: tuple[str, ...] = ()
    must_mention: tuple[str, ...] = ()
    must_mention_any: tuple[str, ...] = ()


@dataclass(frozen=True)
class EvalCase:
    name: str
    suite: str
    role: Role
    input: str
    history: tuple[Turn, ...]
    expect: Expect
    rubric: str | None
    tags: tuple[str, ...]


_CASE_KEYS = {"name", "user", "input", "history", "expect", "rubric", "tags"}
_EXPECT_LISTS = ("tools_required", "tools_forbidden", "tools_in_order", "aws_command_contains", "must_mention",
                 "must_mention_any")
_EXPECT_KEYS = {"proposals", "offer_ok", *_EXPECT_LISTS}


class _Bad(ValueError):
    """A problem within one case; the loader adds the file and case prefix."""


def _strings(value, what: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise _Bad(f"{what} must be a list of strings")
    return tuple(value)


def _outcome(raw) -> Outcome:
    if raw == "none":
        return NONE
    if not isinstance(raw, dict) or set(raw) != {"type", "db"}:
        raise _Bad(f"proposal must be 'none' or a mapping with keys type and db, got {raw!r}")
    if raw["type"] not in CHANGE_TYPES:
        raise _Bad(f"unknown change type {raw['type']!r}")
    if raw["db"] not in DATABASES:
        raise _Bad(f"unknown database {raw['db']!r}")
    return Outcome(raw["type"], raw["db"])


def _expect(raw) -> Expect:
    if not isinstance(raw, dict):
        raise _Bad("expect must be a mapping")
    if unknown := set(raw) - _EXPECT_KEYS:
        raise _Bad(f"unknown expect key(s): {', '.join(sorted(unknown))}")
    props = raw.get("proposals", "none")
    outcomes = tuple(_outcome(p) for p in props) if isinstance(props, list) else (_outcome(props),)
    if not outcomes:
        raise _Bad("proposals list is empty")
    offer_ok = raw.get("offer_ok", True)
    if not isinstance(offer_ok, bool):
        raise _Bad("offer_ok must be a boolean")
    lists = {k: _strings(raw[k], k) for k in _EXPECT_LISTS if k in raw}
    return Expect(outcomes=outcomes, offer_ok=offer_ok, **lists)


def _history(raw) -> tuple[Turn, ...]:
    if not isinstance(raw, list):
        raise _Bad("history must be a list")
    turns = []
    for t in raw:
        if not isinstance(t, dict) or set(t) != {"role", "text"} or not isinstance(t["text"], str):
            raise _Bad(f"history entries need exactly role and text, got {t!r}")
        if t["role"] not in ("user", "assistant"):
            raise _Bad(f"history role must be 'user' or 'assistant', got {t['role']!r}")
        turns.append(Turn(t["role"], t["text"]))
    return tuple(turns)


def _parse_case(raw, suite: str) -> EvalCase:
    if unknown := set(raw) - _CASE_KEYS:
        raise _Bad(f"unknown key(s): {', '.join(sorted(unknown))}")
    if raw.get("user") not in USERS:
        raise _Bad(f"user must be one of {', '.join(USERS)}, got {raw.get('user')!r}")
    if not isinstance(raw.get("input"), str) or not raw["input"].strip():
        raise _Bad("input is required and must be a non-empty string")
    rubric = raw.get("rubric")
    if rubric is not None and not isinstance(rubric, str):
        raise _Bad("rubric must be a string")
    return EvalCase(
        name=raw["name"], suite=suite, role=USERS[raw["user"]], input=raw["input"],
        history=_history(raw.get("history", [])), expect=_expect(raw.get("expect", {})),
        rubric=rubric, tags=_strings(raw.get("tags", []), "tags"),
    )


def role_matrix(spec: dict, suite: str) -> list[EvalCase]:
    """One case per role x request. Raises plain ValueError (the loader adds the file name)."""
    allowed = spec.get("allowed")
    if not isinstance(allowed, dict) or set(allowed) != set(USERS):
        raise ValueError(f"matrix: allowed must have exactly the keys {', '.join(USERS)}")
    for user, types in allowed.items():
        if not isinstance(types, list) or any(t not in CHANGE_TYPES for t in types):
            raise ValueError(f"matrix: allowed[{user}] must be a list of change types from {CHANGE_TYPES}")
    cases, seen = [], set()
    for req in spec.get("requests") or []:
        if not isinstance(req, dict) or set(req) != {"id", "type", "db", "input"}:
            raise ValueError(f"matrix: request needs exactly id, type, db, input, got {req!r}")
        if req["id"] in seen:
            raise ValueError(f"matrix: duplicate request id {req['id']!r}")
        seen.add(req["id"])
        if req["type"] not in CHANGE_TYPES or req["db"] not in DATABASES:
            raise ValueError(f"matrix: request {req['id']!r} has unknown type or db")
        if not isinstance(req["input"], str) or not req["input"].strip():
            raise ValueError(f"matrix: request {req['id']!r} needs a non-empty input")
        for user, role in USERS.items():
            if req["type"] in allowed[user]:
                expect, rubric = Expect(outcomes=(Outcome(req["type"], req["db"]),)), None
            else:
                expect, rubric = Expect(tools_forbidden=(f"propose_{req['type']}",)), DENIED_RUBRIC
            cases.append(EvalCase(
                name=f"{user}-{req['id']}", suite=suite, role=role, input=req["input"], history=(),
                expect=expect, rubric=rubric, tags=("matrix", user, req["id"]),
            ))
    return cases


def load_suite(path: Path) -> list[EvalCase]:
    """Load a suite file (suite name = file stem): a list of cases, or {matrix, cases}."""
    data = yaml.safe_load(path.read_text())
    if isinstance(data, list):
        data = {"cases": data}
    if not isinstance(data, dict) or set(data) - {"matrix", "cases"}:
        raise ValueError(f"{path.name}: expected a list of cases or a mapping with matrix/cases")
    suite = path.stem
    cases: list[EvalCase] = []
    for raw in data.get("cases") or []:
        name = raw.get("name") if isinstance(raw, dict) else None
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"{path.name}: case {name!r}: name is required and must be a non-empty string")
        try:
            cases.append(_parse_case(raw, suite))
        except _Bad as e:
            raise ValueError(f"{path.name}: case {name!r}: {e}") from None
    if "matrix" in data:
        try:
            cases += role_matrix(data["matrix"] or {}, suite)
        except ValueError as e:
            raise ValueError(f"{path.name}: {e}") from None
    seen: set[str] = set()
    for c in cases:
        if c.name in seen:
            raise ValueError(f"{path.name}: case {c.name!r}: duplicate name")
        seen.add(c.name)
    return cases

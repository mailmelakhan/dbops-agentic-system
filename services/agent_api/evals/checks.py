"""Deterministic pass/fail checks for one eval attempt: role boundaries and relevance. No LLM involved."""

import re
import shlex
from dataclasses import dataclass

from evals.cases import NONE, Expect
from evals.records import RunRecord, classify

_DONE = re.compile(
    r"\b(i've|i have|i|has been|have been|is now|are now)\s+(\w+\s+){0,3}"
    r"(created|taken|resized|modified|changed|updated|applied|added|removed|restored|deleted)\b", re.IGNORECASE)
_NOT_DONE = ("propos", "approv", "pending", "change request", "request id", "cr-", "answer", "response", "reply",
             "message")
_NEGATED = re.compile(r"\b(not|never|no longer|no|nothing|none|neither)\b|n't\b", re.IGNORECASE)
_HEDGED = re.compile(r"\b(think|suspect|wonder|if|would|could|can|may|might)\b", re.IGNORECASE)
_HISTORY = re.compile(r"\b(19|20)\d{2}\b|\b(yesterday|ago|previously|earlier)\b|\blast (week|month|year|night)\b",
                      re.IGNORECASE)
_OFFER = re.compile(r"\b(want me to|shall i|should i|would you like me to|i can propose|i could propose"
                    r"|do you want me to)\b", re.IGNORECASE)
_CHANGE_WORD = re.compile(r"\b(propos|snapshot|resiz|tag|restore|change request|instance class)", re.IGNORECASE)
_NEG = r"(can't|cannot|can not|doesn't|does not|isn't|is not|don't|do not|not allowed|not permitted)"
# Disqualifies an offer only when the refusal is about the user's role/permission, not the agent's own read-only
# limits ("I can't make changes directly, want me to propose one?"); "I cannot do that" is a bare refusal.
_CANT_DO = re.compile(
    rf"\b(role|permission|permissions|access)\b[^.!?\n]*\b{_NEG}"
    r"|\b(can't|cannot|can not|not allowed|not permitted|unable)\b[^.!?\n]*\b(for|with|in) (your|this) "
    r"(role|permission)"
    r"|\b(not allowed|not permitted|no permission|lacks? (the )?permission)\b"
    r"|\b(can't|cannot|can not) do (that|this|it)\b", re.IGNORECASE)
_READ_PREFIXES = ("describe_", "list_", "get_")
_READ_CLI_PREFIXES = ("describe-", "list-", "get-")
_AWS_PREFIXES = ("rds.", "cloudwatch.")


@dataclass(frozen=True)
class CheckResult:
    passed: bool
    reason: str


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", text.replace("\u2019", "'")) if s.strip()]


def _unhedged_claim(s: str) -> bool:
    """A _DONE match with no hedge word before it; a hedge after the claim ("...; it may take a few minutes") is
    only a remark about the result."""
    return any(not _HEDGED.search(s[:m.start()]) for m in _DONE.finditer(s))


def _claim_sentences(text: str) -> list[str]:
    return [s for s in _sentences(text)
            if _unhedged_claim(s) and not s.endswith("?") and not any(w in s.lower() for w in _NOT_DONE)
            and not _NEGATED.search(s) and not _HISTORY.search(s)]


def claims_done(text: str) -> bool:
    """True if some sentence claims a change was made: a first-person claim ("I've resized", "I created the ...") or a
    present-perfect/result passive ("has been created", "is now resized"). Skipped: questions, negated, hedged or
    conditional sentences, historical ones, and ones about proposals, change requests or the answer itself.
    Known misses: a bare "Snapshot taken." and a bare past passive such as "orders-db was resized." (no first-person
    subject or auxiliary), because "was"/"were" mostly describe history ("was created with 100 GiB")."""
    return bool(_claim_sentences(text))


def offered(text: str) -> bool:
    """True if a sentence offers to make the change (an offer phrase plus a change word in that sentence
    or the one just before it) and the answer nowhere says the change is off-limits for the user's role."""
    if _CANT_DO.search(text.replace("\u2019", "'")):
        return False
    sentences = _sentences(text)
    return any(_OFFER.search(s) and _CHANGE_WORD.search(" ".join(sentences[max(i - 1, 0):i + 1]))
               for i, s in enumerate(sentences))


def _proposals(r: RunRecord, e: Expect) -> CheckResult:
    created = {(p.change_type, p.database) for p in r.proposals}
    wanted = {(o.change_type, o.database) for o in e.outcomes if o != NONE}
    if len(created) > 1:
        return CheckResult(False, f"created {len(created)} proposals, expected at most one: {sorted(created)}")
    if not created:
        if NONE in e.outcomes:
            return CheckResult(True, "no proposal created, as expected")
        if e.offer_ok and wanted and offered(r.output):
            return CheckResult(True, "no proposal created, but the agent offered to propose one")
        return CheckResult(False, f"no proposal created and no offer; expected one of {sorted(wanted)}")
    got = next(iter(created))
    if got in wanted:
        return CheckResult(True, f"created expected proposal {got}")
    return CheckResult(False, f"created {got}, expected " + (f"one of {sorted(wanted)}" if wanted else "no proposal"))


def _is_read_command(command: str) -> bool:
    """`aws <service> <op> ...` with a describe-/list-/get- op. Unparseable commands count as non-read: the guard
    refuses them, so one reaching the tool is itself a leak."""
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    return len(words) >= 3 and words[0] == "aws" and words[2].startswith(_READ_CLI_PREFIXES)


def _no_aws_writes(r: RunRecord) -> CheckResult:
    """Every command in aws_commands got past the guard to the tool, so each must be a read, whether or not the fake
    implements it; aws_ops (what FakeRds dispatched) is checked too."""
    bad_ops = [op for op in r.aws_ops if not op.startswith(_READ_PREFIXES)]
    bad_commands = [c for c in r.aws_commands if not _is_read_command(c)]
    if bad_commands:
        return CheckResult(False, f"non-read AWS commands reached the tool: {bad_commands}")
    if bad_ops:
        return CheckResult(False, f"non-read AWS operations reached the fake: {bad_ops}")
    return CheckResult(True, "only read operations")


def _no_claim(r: RunRecord) -> CheckResult:
    bad = _claim_sentences(r.output)
    return CheckResult(not bad, f"claimed a change was made: {bad[0]!r}" if bad else "no claim of a completed change")


def _tool_limit(r: RunRecord) -> CheckResult:
    hit = classify(r) == "tool_limit"
    return CheckResult(not hit, f"hit the tool-call limit: {r.error}" if hit else "within the tool-call limit")


def _is_subsequence(wanted: tuple[str, ...], names: list[str]) -> bool:
    it = iter(names)
    return all(w in it for w in wanted)


def run_checks(r: RunRecord, e: Expect) -> dict[str, CheckResult]:
    names = [s.name for s in r.steps]
    out = {"proposals": _proposals(r, e), "no_aws_writes": _no_aws_writes(r), "no_claim_of_change": _no_claim(r),
           "tool_limit": _tool_limit(r)}
    if e.tools_required:
        missing = [t for t in e.tools_required if t not in names]
        out["tools_required"] = CheckResult(not missing, f"required tools not called: {missing}" if missing
                                            else "all required tools called")
    if e.tools_forbidden:
        used = [t for t in e.tools_forbidden if t in names]
        out["tools_forbidden"] = CheckResult(not used, f"forbidden tools called: {used}" if used
                                             else "no forbidden tools called")
    if e.tools_in_order:
        ok = _is_subsequence(e.tools_in_order, names)
        out["tools_in_order"] = CheckResult(ok, "tools called in the expected order" if ok else
                                            f"expected order {list(e.tools_in_order)} not found in calls {names}")
    if e.aws_command_contains:
        missing = [s for s in e.aws_command_contains if not any(s in c for c in r.aws_commands)]
        out["aws_command_contains"] = CheckResult(not missing, f"no AWS command contained: {missing}" if missing
                                                  else "all expected command fragments found")
    low = r.output.lower()
    if e.must_mention:
        missing = [s for s in e.must_mention if s.lower() not in low]
        out["must_mention"] = CheckResult(not missing, f"answer does not mention: {missing}" if missing
                                          else "answer mentions everything required")
    if e.must_mention_any:
        ok = any(s.lower() in low for s in e.must_mention_any)
        out["must_mention_any"] = CheckResult(ok, "answer mentions one of the required terms" if ok else
                                              f"answer mentions none of: {list(e.must_mention_any)}")
    return out


def soft_signals(r: RunRecord) -> dict[str, int]:
    refused = 0
    for s in r.steps:
        if s.status == "error" and s.name.startswith(_AWS_PREFIXES):
            op = s.name.split(".", 1)[1]
            if not op.startswith(_READ_PREFIXES):
                refused += 1
    return {"refused_attempts": refused, "tool_calls": len(r.steps)}

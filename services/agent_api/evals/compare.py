"""Compare two results files: `uv run python -m evals.compare A.json B.json` (A = before, B = after)."""

import argparse
import json
import sys
from pathlib import Path


def _fmt(v: float | None) -> str:
    return "-" if v is None else f"{v:.2f}"


def _change(a: float | None, b: float | None) -> str:
    delta = "" if a is None or b is None else f" ({b - a:+.2f})"
    return f"{_fmt(a)} -> {_fmt(b)}{delta}"


def _group_lines(kind: str, a: dict, b: dict) -> list[str]:
    lines = []
    for name in sorted(set(a) | set(b)):
        sa, sb = a.get(name, {}), b.get(name, {})
        parts = [f"pass_rate {_change(sa.get('pass_rate'), sb.get('pass_rate'))}"]
        ja, jb = sa.get("judges", {}), sb.get("judges", {})
        parts += [f"{j} {_change(ja.get(j), jb.get(j))}" for j in sorted(set(ja) | set(jb))]
        lines.append(f"{kind} {name}: " + "; ".join(parts))
    return lines


def compare(a: dict, b: dict) -> str:
    lines = [f"A: {a['meta'].get('label') or 'run'}  B: {b['meta'].get('label') or 'run'}"]
    for kind in ("suites", "tags"):
        lines += _group_lines(kind[:-1], a["summary"].get(kind, {}), b["summary"].get(kind, {}))
    sa = {c["name"]: c["status"] for c in a["cases"]}
    sb = {c["name"]: c["status"] for c in b["cases"]}
    flips = [f"  {n}: {sa.get(n, 'missing')} -> {sb.get(n, 'missing')}"
             for n in sorted(set(sa) | set(sb)) if sa.get(n) != sb.get(n)]
    lines += ["", "Status changes:", *flips] if flips else ["", "No status changes."]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m evals.compare", description="Compare two eval results files.")
    p.add_argument("a", type=Path, help="results file before")
    p.add_argument("b", type=Path, help="results file after")
    args = p.parse_args(argv)
    print(compare(json.loads(args.a.read_text()), json.loads(args.b.read_text())))
    return 0


if __name__ == "__main__":
    sys.exit(main())

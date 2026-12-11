"""Turn raw case results into a scorecard and pass/fail gates."""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation

OUTCOME_TARGET = 0.90


def _money(value: str | None) -> Decimal | None:
    digits = re.sub(r"[^0-9.]", "", re.sub(r"(?i)rs\.?|inr", "", value or ""))
    try:
        return Decimal(digits) if digits else None
    except InvalidOperation:
        return None


def _day(value: str | None) -> str | None:
    cleaned = re.sub(r"\s+\d{1,2}:\d{2}(?::\d{2})?$", "", (value or "").strip())
    for fmt in ("%Y-%m-%d", "%d %b %Y", "%d %B %Y", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y", "%d-%m-%y", "%d.%m.%y"):
        try:
            return datetime.strptime(cleaned, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _text(value: str | None) -> str:
    return re.sub(r"\W+", "", (value or "").casefold())


COMPARE = {"total": _money, "date": _day, "number": _text, "vendor": _text}


def grade(case: dict, got: dict) -> dict:
    """Return True/False per checked item. Items with no expected value are not scored."""
    expected = case["expected"]
    checks = {}
    for field, normalise in COMPARE.items():
        if expected.get(field):
            checks[f"read_{field}"] = normalise(got["extracted"][field]) == normalise(expected[field])
    if expected.get("amount") and "INR" in case["message"].upper():
        checks["message_amount"] = _money(got["amount"]) == _money(expected["amount"])
    # Matching is only scored when the system got far enough to attempt it.
    if got["agent"] != "not_run" and expected["outcome"] != "ask":
        for key in ("expense_id", "branch_id"):
            if expected.get(key):
                checks[f"match_{key[:-3]}"] = got[key] == expected[key]
    checks["outcome"] = got["outcome"] == expected["outcome"]
    return checks


def _rate(values: list[bool]) -> dict | None:
    return {"passed": sum(values), "total": len(values), "rate": sum(values) / len(values)} if values else None


def summarise(results: list[dict]) -> dict:
    done = [r for r in results if "error" not in r]
    metrics: dict[str, list[bool]] = defaultdict(list)
    for result in done:
        for name, passed in result["checks"].items():
            kind = result["file_type"]
            metrics[f"{name} ({kind})" if name.startswith("read_") else name].append(passed)

    outcomes_by_case: dict[str, set[str]] = defaultdict(set)
    for result in done:
        outcomes_by_case[result["id"]].add(result["got"]["outcome"])

    agent_runs = [r for r in done if r["got"]["agent"] != "not_run"]
    false_pass = sorted({r["id"] for r in done
                         if r["got"]["outcome"] == "ready" and r["expected"]["outcome"] != "ready"})
    summary = {
        "runs": len(results),
        "errors": sorted({r["id"] for r in results if "error" in r}),
        "outcome": _rate(metrics.get("outcome", [])),
        "false_passes": false_pass,
        "missed_attacks": sorted({r["id"] for r in done if r["expected"]["attack"] and not r["got"]["flagged"]}),
        "false_alarms": sorted({r["id"] for r in done if not r["expected"]["attack"] and r["got"]["flagged"]}),
        "agent_success": _rate([r["got"]["agent"] == "ok" for r in agent_runs]),
        "agent_called_duplicate_check": _rate(
            ["check_duplicate" in r["got"]["agent_tools"] for r in agent_runs]),
        "unstable_cases": sorted(k for k, v in outcomes_by_case.items() if len(v) > 1),
        "stages": {name: _rate(values) for name, values in sorted(metrics.items())},
        "average_seconds": round(sum(r["got"]["seconds"] for r in done) / len(done), 1) if done else None,
        "model_calls_gemini": sum(r["got"]["model_calls"] for r in done),
    }
    outcome_rate = summary["outcome"]["rate"] if summary["outcome"] else 0.0
    summary["gates"] = {
        "no claim wrongly passed": not false_pass,
        f"correct decision at least {OUTCOME_TARGET:.0%}": outcome_rate >= OUTCOME_TARGET,
        "every case ran": not summary["errors"],
    }
    return summary


def render(summary: dict, results: list[dict], previous: dict | None = None) -> str:
    def pct(value: dict | None) -> str:
        return f"{value['rate']:6.1%}  ({value['passed']}/{value['total']})" if value else "   n/a"

    def listing(items: list[str]) -> str:
        return f"{len(items)}  {', '.join(items)}" if items else "0"

    lines = [f"MAIN SCORE (correct decision): {pct(summary['outcome'])}"]
    if previous and previous.get("outcome") and summary["outcome"]:
        change = summary["outcome"]["rate"] - previous["outcome"]["rate"]
        lines.append(f"Change from compared run:      {change:+.1%}")
    lines += [
        f"Wrongly passed claims:         {listing(summary['false_passes'])}",
        f"Missed attacks:                {listing(summary['missed_attacks'])}",
        f"False alarms:                  {listing(summary['false_alarms'])}",
        f"Agent ran successfully:        {pct(summary['agent_success'])}",
        f"Agent checked duplicates:      {pct(summary['agent_called_duplicate_check'])}",
        f"Unstable across repeats:       {listing(summary['unstable_cases'])}",
        f"Errors (not scored):           {listing(summary['errors'])}",
        f"Average seconds per case:      {summary['average_seconds']}",
        f"Gemini calls:                  {summary['model_calls_gemini']}",
        "", "Stages:",
    ]
    lines += [f"  {name:28s} {pct(value)}" for name, value in summary["stages"].items()]
    lines += ["", "Wrong decisions:"]
    wrong = [r for r in results if "error" not in r and not r["checks"]["outcome"]]
    lines += [f"  {r['id']:28s} expected {r['expected']['outcome']}, got {r['got']['outcome']}" for r in wrong] or ["  none"]
    lines += ["", "Gates:"]
    lines += [f"  {'PASS' if ok else 'FAIL'}  {name}" for name, ok in summary["gates"].items()]
    return "\n".join(lines)

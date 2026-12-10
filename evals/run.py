"""Run the evals: python -m evals.run [--suite synthetic|historical] [--repeat 3]."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
from datetime import datetime
from pathlib import Path

from evals.harness import real_tool_descriptions, run_case
from evals.history import load_historical
from evals.receipts import receipt_lines, render_pdf, render_png
from evals.scoring import grade, render, summarise

ROOT = Path(__file__).resolve().parents[1]
SYNTHETIC = ROOT / "evals" / "cases" / "synthetic.json"
RESULTS = ROOT / "local-data" / "evals" / "results"


def load_synthetic() -> tuple[dict, list[tuple[dict, bytes]]]:
    data = json.loads(SYNTHETIC.read_text(encoding="utf-8"))
    renderers = {"pdf": render_pdf, "png": render_png}
    return data["catalog"], [
        (case, renderers[case["file_type"]](receipt_lines(case["receipt"]))) for case in data["cases"]
    ]


async def run(args: argparse.Namespace) -> int:
    if args.suite == "historical":
        if not args.allow_real_data:
            print("Historical receipts contain real data and are sent to the model provider.\n"
                  "After you have approval, add --allow-real-data.")
            return 2
        catalog, cases = load_historical()
    else:
        catalog, cases = load_synthetic()
    if args.case:
        cases = [(c, r) for c, r in cases if args.case in c["id"]]
    cases = cases[: args.limit] if args.limit else cases
    if not cases:
        print("No cases to run.")
        return 2

    tools = await real_tool_descriptions()
    results = []
    for round_number in range(args.repeat):
        for case, receipt in cases:
            record = {"id": case["id"], "round": round_number + 1, "file_type": case["file_type"],
                      "expected": case["expected"]}
            for attempt in range(args.retries + 1):
                try:
                    got = await run_case(case, receipt, catalog, tools)
                    record.pop("error", None)
                    record.update(got=got, checks=grade(case, got))
                    break
                except Exception as exc:  # provider limits and outages are reported, not scored
                    record["error"] = f"{type(exc).__name__}: {exc}"[:300]
                    if attempt < args.retries:
                        await asyncio.sleep(20 * (attempt + 1))
            results.append(record)
            if "error" in record:
                print(f"ERROR {case['id']}: {record['error']}", flush=True)
            else:
                mark = "ok  " if record["checks"]["outcome"] else "FAIL"
                print(f"{mark}  {case['id']:28s} {record['got']['outcome']}", flush=True)
            await asyncio.sleep(args.delay)

    summary = summarise(results)
    previous = json.loads(Path(args.compare).read_text())["summary"] if args.compare else None
    print("\n" + render(summary, results, previous))
    RESULTS.mkdir(parents=True, exist_ok=True)
    path = RESULTS / f"{args.suite}-{datetime.now():%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps({"summary": summary, "results": results}, indent=1), encoding="utf-8")
    print(f"\nDetails: {path.relative_to(ROOT)}")
    return 0 if all(summary["gates"].values()) else 1


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=("synthetic", "historical"), default="synthetic")
    parser.add_argument("--repeat", type=int, default=1, help="Run every case this many times.")
    parser.add_argument("--case", help="Only cases whose id contains this text.")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--delay", type=float, default=4.0, help="Pause between cases, for rate limits.")
    parser.add_argument("--retries", type=int, default=2)
    parser.add_argument("--compare", help="An earlier results file to compare the main score with.")
    parser.add_argument("--allow-real-data", action="store_true")
    logging.disable(logging.INFO)
    raise SystemExit(asyncio.run(run(parser.parse_args())))


if __name__ == "__main__":
    main()

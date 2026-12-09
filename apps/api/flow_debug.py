"""Local, opt-in debugger stops for the expense claim workflow."""
import os
import pdb
import sys


def pause_flow(stage: str) -> None:
    selection = os.getenv("EXPENSE_DEBUG_FLOW", "")
    stages = {value.strip() for value in selection.split(",")}
    if "all" not in stages and stage not in stages:
        return
    print(f"[Expense debug] {stage}", file=sys.stderr, flush=True)
    caller = sys._getframe(1)
    debugger = pdb.Pdb()
    debugger.set_trace(caller)
    # Keep the first stop in the caller, even if its next line calls a function.
    debugger.stopframe = caller

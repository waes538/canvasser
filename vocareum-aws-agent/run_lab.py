#!/usr/bin/env python3
"""Convenient entry point for running Vocareum AWS labs.

Usage example::

    ./run_lab.py --labs "189-[JAWS]" [options]

Options (mirroring ``main.py``):

* ``--labs``      – comma‑separated list of lab identifiers. Omit it to get a numbered
                    list of unsubmitted Canvas labs and pick by number.
* ``--dry-run``   – plan the tasks and exit without executing.
* ``--skip-submit`` – execute the lab but do **not** submit for grading.
* ``--confirm-submit`` – ask for confirmation before submitting.
* ``--headless``  – run the browser in headless mode.
* ``--no-narrate`` – disable spoken narration.

The script simply forwards the arguments to ``main.main()`` while exposing a
single‑file executable that can be placed in ``PATH`` for quick use.
"""
import argparse
import os
import sys
from pathlib import Path

# Ensure the project root is on ``sys.path`` so imports work when invoked directly.
PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# ``main.py`` defines a ``main()`` function that reads ``sys.argv`` directly.
# We import it lazily after adjusting ``sys.path``.
try:
    from main import main as _main  # noqa: E402
    _MAIN_IMPORT_ERROR: "ModuleNotFoundError | None" = None
except ModuleNotFoundError as exc:  # pragma: no cover - only on a partial copy of the folder
    # Copying run_lab.py (or a changed-files bundle) without its siblings used to surface as a
    # bare traceback pointing at an internal import. Say what is actually wrong instead.
    _main = None
    _MAIN_IMPORT_ERROR = exc

def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run one or many Vocareum AWS labs")
    parser.add_argument(
        "--labs",
        help="Lab name(s) or comma‑separated list. Omit to choose from a numbered list of unsubmitted labs.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Only plan, do not execute")
    parser.add_argument("--skip-submit", action="store_true", help="Do not submit the lab after execution")
    parser.add_argument(
        "--submit-with-failures",
        action="store_true",
        help="Submit even when tasks failed verification (default: keep the lab open instead)",
    )
    parser.add_argument(
        "--confirm-submit",
        action="store_true",
        help="Prompt for confirmation before submitting",
    )
    parser.add_argument("--headless", action="store_true", help="Run browser headless")
    parser.add_argument("--force-rerun", action="store_true", help="Run labs even if already graded")
    parser.add_argument("--inspect-dom", action="store_true", help="Dump the lab page state and exit")
    parser.add_argument(
        "--reset-session",
        action="store_true",
        help="Delete the saved browser profile first, so you sign in to Canvas and AWS again",
    )
    narrate_group = parser.add_mutually_exclusive_group()
    narrate_group.add_argument("--narrate", dest="narrate", action="store_true", default=True, help="Enable narration (default)")
    narrate_group.add_argument("--no-narrate", dest="narrate", action="store_false", help="Disable narration")
    return parser.parse_args()

MISSING_MODULE_HELP = (
    "run_lab.py must sit in the same folder as its sibling modules "
    "(main.py, browser_manager.py, narrator.py, config.py, lab_solver.py, vocareum_controller.py). "
    "Get the whole folder (git clone / git pull) rather than copying individual files."
)


def main() -> int:
    if _main is None:
        detail = str(_MAIN_IMPORT_ERROR) if _MAIN_IMPORT_ERROR else "a sibling module is missing"
        print(f"Cannot start: {detail} {MISSING_MODULE_HELP}", file=sys.stderr)
        return 2
    args = _parse_args()
    labs: list[str] = []
    if args.labs is not None:
        labs = [item.strip() for item in args.labs.split(",") if item.strip()]
        # --labs was given but held nothing: a typo, not a request for the picker.
        if not labs:
            print("No lab identifiers given.", file=sys.stderr)
            return 2
    # Propagate flags via environment variables expected by ``config.AgentConfig``.
    os.environ["HEADLESS"] = str(args.headless)
    os.environ["VOICE_ENABLED"] = str(args.narrate).lower()
    # ``main.py`` reads ``sys.argv``; we rebuild it to include the original args.
    sys.argv = [sys.argv[0]]
    if labs:
        sys.argv.append("--labs")
        # ``--labs`` uses nargs="+" in main.py, so each comma-separated lab becomes its own argument.
        sys.argv.extend(labs)
    # With no --labs, main.py lists the unsubmitted labs and asks for a number.
    if args.dry_run:
        sys.argv.append("--dry-run")
    if args.skip_submit:
        sys.argv.append("--skip-submit")
    if args.submit_with_failures:
        sys.argv.append("--submit-with-failures")
    if args.confirm_submit:
        sys.argv.append("--confirm-submit")
    if args.headless:
        sys.argv.append("--headless")
    if args.force_rerun:
        sys.argv.append("--force-rerun")
    if args.inspect_dom:
        sys.argv.append("--inspect-dom")
    if args.reset_session:
        sys.argv.append("--reset-session")
    # Always pass the choice explicitly: main.py's flag defaults to False, so omitting
    # --narrate silently turned narration off no matter what the environment said.
    sys.argv.append("--narrate" if args.narrate else "--no-narrate")
    # Delegate to the original entry point.
    return _main()

if __name__ == "__main__":
    sys.exit(main())

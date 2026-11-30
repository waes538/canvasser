from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from playwright.sync_api import Page

from browser_manager import BrowserManager, CanvasLoginRequired
from config import AgentConfig, setup_logging
from lab_solver import (
    LLMClient,
    LLMConfigurationError,
    LabSolver,
    resolve_lab_region,
    verify_aws_identity,
)
from narrator import Narrator
from vocareum_controller import AWSCredentials, VocareumController


def append_result(results_file: Path, entry: dict[str, Any]) -> None:
    existing: list[dict[str, Any]] = []
    if results_file.exists():
        try:
            loaded = json.loads(results_file.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                existing = loaded
        except Exception:
            existing = []
    existing.append(entry)
    results_file.write_text(json.dumps(existing, indent=2), encoding="utf-8")


def is_lab_completed_in_results(results_file: Path, label: str) -> bool:
    if not results_file.exists():
        return False
    try:
        loaded = json.loads(results_file.read_text(encoding="utf-8"))
        if not isinstance(loaded, list):
            return False
        target_norm = label.strip().lower()
        for entry in loaded:
            if entry.get("status") != "submitted":
                continue
            sub = entry.get("submission") or {}
            if sub.get("passed") is not True and sub.get("already_submitted") is not True:
                continue
            recorded = str(entry.get("target") or entry.get("lab_name") or "").strip().lower()
            if recorded and (target_norm in recorded or recorded in target_norm):
                return True
    except Exception:
        return False
    return False


def clear_aws_env() -> None:
    for key in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_DEFAULT_REGION",
        "AWS_REGION",
    ):
        os.environ.pop(key, None)


def safe_page_url(page: Any) -> str:
    """Reads a page URL without letting a closed or crashed page hide the run record."""
    try:
        return str(page.url) if page is not None else ""
    except Exception:
        return ""


def record_result(results_file: Path, record: dict[str, Any], logger: logging.Logger) -> None:
    """Appends the run record, logging instead of aborting when the results file cannot be written."""
    try:
        append_result(results_file, record)
    except OSError as exc:
        logger.error("Could not write %s: %s", results_file, exc)


def safe_close_lab_tabs(browser: BrowserManager, logger: logging.Logger) -> None:
    """Tab cleanup must never turn a finished run into a failed one."""
    try:
        browser.close_lab_tabs()
    except Exception as exc:
        logger.warning("Could not close lab tabs: %s", exc)


def summarise_task_failures(task_results: list[dict[str, Any]]) -> list[str]:
    """Lists the tasks that did not pass, in the words a person needs to fix them."""
    problems: list[str] = []
    total = len(task_results)
    for index, task in enumerate(task_results, start=1):
        status = str(task.get("status") or "unknown")
        if status == "passed":
            continue
        details = " ".join(str(task.get("details") or "").split())[:200]
        line = f"[{index}/{total}] {task.get('title') or task.get('id') or 'task'} — {status}"
        if details:
            line += f": {details}"
        problems.append(line)
    return problems


def reset_browser_session(config: AgentConfig, logger: logging.Logger) -> None:
    """Deletes the saved browser profile so the next run has to sign in again."""
    target = Path(config.browser_session_dir).expanduser().resolve()
    # Only ever delete a profile directory: resetting must not be able to walk up into home.
    if target.name in ("", ".", "..") or target == Path.home().resolve() or target == Path(target.anchor):
        logger.warning("Refusing to delete %s as a browser profile.", target)
        return
    if not target.exists():
        logger.info("No saved browser session at %s; nothing to reset.", target)
        return
    shutil.rmtree(target, ignore_errors=True)
    logger.info("Deleted the saved browser session at %s; this run will ask you to sign in.", target)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Autonomous Canvas LMS + Vocareum AWS Lab Agent")
    parser.add_argument("--labs", nargs="+", help="Ordered list of Canvas lab title prefixes/substrings or URLs.")
    parser.add_argument("--lab-name", help="Substring of a single Canvas module item name.")
    parser.add_argument("--lab-url", help="Direct Canvas assignment URL or labs.vocareum.com URL.")
    parser.add_argument("--dry-run", action="store_true", help="Print planned AWS CLI actions without executing.")
    parser.add_argument("--confirm-submit", action="store_true", help="Ask confirmation before clicking Submit.")
    parser.add_argument("--skip-submit", action="store_true", help="Run tasks without submitting the lab.")
    parser.add_argument(
        "--submit-with-failures",
        action="store_true",
        help="Submit even when tasks failed verification (the default keeps the lab open instead).",
    )
    parser.add_argument("--force-rerun", action="store_true", help="Re-run labs even if already graded 1/1.")
    parser.add_argument("--stop-on-error", action="store_true", help="Stop batch if any lab fails.")
    parser.add_argument("--inspect-dom", action="store_true", help="Dump Vocareum iframe DOM and exit.")
    parser.add_argument(
        "--reset-session",
        action="store_true",
        help="Delete the saved browser profile first, so Canvas and AWS sign-in are repeated.",
    )
    parser.add_argument("--headless", action="store_true", help="Run Chromium headless.")
    parser.add_argument("--narrate", action=argparse.BooleanOptionalAction, default=False, help="Enable voice narration.")
    parser.add_argument("--env-file", default=".env", help="Path to .env file.")
    return parser.parse_args()


def process_vocareum_page(
    voc_page: Page,
    label: str,
    args: argparse.Namespace,
    config: AgentConfig,
    browser: BrowserManager,
    narrator: Narrator,
    logger: logging.Logger,
) -> bool:
    checkpoint_file = config.logs_dir / "checkpoints.json"
    run_record: dict[str, Any] = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "target": label,
        "vocareum_url": safe_page_url(voc_page),
        "dry_run": args.dry_run,
        "status": "started",
    }
    try:
        vocareum = VocareumController(voc_page, browser.context, config, narrator=narrator)
        if args.inspect_dom:
            vocareum.inspect_dom()
            return True

        existing_grade = vocareum.is_lab_already_submitted()
        if existing_grade and not args.force_rerun and not args.dry_run:
            score, max_score = existing_grade.get("score"), existing_grade.get("max_score")
            logger.info(
                "Skipping '%s' — already %s.",
                label,
                f"graded ({score}/{max_score})" if score is not None else "submitted earlier",
            )
            # Remember the grade here, so the picker stops offering this lab on later runs even
            # when Canvas never marked the item submitted.
            run_record["status"] = "submitted"
            run_record["submission"] = existing_grade
            record_result(config.results_file, run_record, logger)
            # An already-graded lab can still be sitting there with its sandbox running.
            try:
                vocareum.wait_for_ui_to_settle(2.0)
                vocareum.end_lab()
                vocareum.wait_for_ui_to_settle(2.0)
            except Exception as exc:
                logger.warning("Could not end the already-graded lab session: %s", exc)
            safe_close_lab_tabs(browser, logger)
            return True

        has_aws_sandbox = vocareum.start_lab()
        instructions_md = vocareum.extract_instructions()
        solver = LabSolver(config, narrator=narrator)

        if args.dry_run:
            plan = solver.plan_tasks(instructions_md, region=config.aws_default_region)
            print("\n" + solver.format_dry_run_plan(plan))
            run_record["status"] = "dry_run_completed"
            run_record["clanned_tasks"] = [t.model_dump() for t in plan.tasks]
            record_result(config.results_file, run_record, logger)
            return True

        creds: AWSCredentials | None = None
        aws_console_page = None
        region = config.aws_default_region
        if has_aws_sandbox:
            creds = vocareum.extract_aws_credentials()
            # The lab names its region; the temporary credentials usually do not.
            region = resolve_lab_region(instructions_md, creds.region, logger)
            creds.region = region
            verify_aws_identity(creds, logger)
            aws_console_page = vocareum.open_aws_console()
            browser.aws_console_page = aws_console_page

        plan = solver.plan_tasks(instructions_md, region=region)
        task_results = solver.execute_plan(
            plan,
            creds,
            aws_console_page=aws_console_page,
            checkpoint_file=checkpoint_file,
            lab_key=label,
        )
        run_record["tasks"] = task_results

        if args.skip_submit or not has_aws_sandbox:
            run_record["status"] = "completed_without_submit"
            record_result(config.results_file, run_record, logger)
            return True

        failures = summarise_task_failures(task_results)
        if failures and not args.submit_with_failures:
            # Submitting with unverified tasks spends an attempt on a grade that teaches nothing.
            # Leaving the sandbox open is what makes a retry worth anything.
            logger.error(
                "Not submitting '%s': %d of %d tasks did not pass.", label, len(failures), len(task_results)
            )
            print(f"\nNot submitting '{label}' — these tasks did not pass:", flush=True)
            for line in failures:
                logger.error("  %s", line)
                print(f"  {line}", flush=True)
            print(
                "The lab is still open. Fix the gap and rerun with --force-rerun, "
                "or pass --submit-with-failures to submit anyway.",
                flush=True,
            )
            narrator.say(
                f"Not submitting {label}",
                f"{len(failures)} of {len(task_results)} tasks did not pass. The lab stays open so it can be retried.",
            )
            run_record["failures"] = failures
            run_record["status"] = "not_submitted_tasks_failed"
            record_result(config.results_file, run_record, logger)
            return True

        grade_result = vocareum.submit_lab(confirm_submit=args.confirm_submit)
        if grade_result.get("submitted"):
            # Submitting does not stop the sandbox: the lab stays "open" on the toolbar and keeps
            # holding the account's session until End Lab is clicked. Let the grade land first,
            # then end it and let the toolbar settle before this run moves on.
            try:
                vocareum.wait_for_ui_to_settle()
                vocareum.end_lab()
                vocareum.wait_for_ui_to_settle()
            except Exception as exc:
                logger.warning("Could not end the lab session: %s", exc)
        run_record["submission"] = grade_result
        run_record["status"] = "submitted" if grade_result.get("submitted") else "submit_aborted"
        record_result(config.results_file, run_record, logger)
        safe_close_lab_tabs(browser, logger)
        return True
    except Exception as exc:
        logger.exception("Lab '%s' failed: %s", label, exc)
        try:
            browser.capture_screenshot(voc_page, f"failure_{label}")
        except Exception as shot_exc:
            logger.warning("Could not capture failure screenshot: %s", shot_exc)
        run_record["status"] = "failed"
        run_record["error"] = str(exc)
        record_result(config.results_file, run_record, logger)
        return False
    finally:
        clear_aws_env()


def main() -> int:
    args = parse_args()
    try:
        config = AgentConfig.from_env(env_path=args.env_file, headless=args.headless, voice_enabled=args.narrate)
    except ValueError as exc:
        # Logging is not configured yet, so report the bad setting instead of a traceback.
        print(f"Invalid configuration: {exc}", file=sys.stderr)
        return 2
    logger = setup_logging(config.logs_dir)

    if args.reset_session:
        reset_browser_session(config, logger)

    if not args.inspect_dom and not args.dry_run and shutil.which("aws") is None:
        # aws_cli is the planner's preferred mode: without the CLI almost every task fails and the
        # lab still gets submitted, scoring near zero with no obvious cause.
        logger.warning(
            "The AWS CLI ('aws') is not on PATH. aws_cli tasks will fail and the lab would be submitted "
            "with little or no credit. Install it (macOS: 'brew install awscli') and re-run."
        )

    # Planning runs on every lab, so reject a missing or non-API key before a sandbox is opened and billed.
    if not args.inspect_dom:
        try:
            LLMClient(config).check_credentials()
        except LLMConfigurationError as exc:
            logger.error("Cannot plan lab tasks: %s", exc)
            return 2

    requested_labs: list[str] = list(args.labs or [])
    if args.lab_url:
        requested_labs.append(args.lab_url)
    elif args.lab_name:
        requested_labs.append(args.lab_name)

    failures = 0
    with Narrator(enabled=config.voice_enabled, rate=config.voice_rate, voice=config.voice_name) as narrator:
        browser = BrowserManager(config, narrator=narrator)
        try:
            browser.start()
        except Exception as exc:
            # Starting the browser is environment setup, not a lab attempt: report it, do not traceback.
            logger.error("Could not launch the browser: %s", exc)
            logger.error(
                "This machine needs a display, HEADLESS=true, or the Chromium build "
                "('python -m playwright install chromium'). No lab was opened."
            )
            return 3

        with browser:
            if not requested_labs:
                try:
                    requested_labs = browser.prompt_unsubmitted_labs()
                except CanvasLoginRequired as exc:
                    logger.error("%s", exc)
                    return 3
                if not requested_labs: 
                    return 0

            for idx, target in enumerate(requested_labs, start=1):
                if not args.force_rerun and not args.dry_run and is_lab_completed_in_results(config.results_file, target):
                    logger.info("=== Skipping Lab %d/%d '%s' (already passed 1/1 in results.json) ===", idx, len(requested_labs), target)
                    continue
                logger.info("=== Queued Lab %d/%d: %s ===", idx, len(requested_labs), target)
                # Nothing left over from the previous lab should be spoken over this one.
                narrator.clear()
                try:
                    is_url = target.lower().startswith(("http://", "https://"))
                    voc_page, resolved_title = browser.navigate_to_lab(
                        lab_url=(target if is_url else None),
                        lab_name=(None if is_url else target),
                    )
                    ok = process_vocareum_page(voc_page, resolved_title, args, config, browser, narrator, logger)
                    if not ok:
                        failures += 1
                        if args.stop_on_error:
                            break
                except CanvasLoginRequired as exc:
                    # No terminal for SSO/MFA: every remaining lab needs the same login, so stop cleanly.
                    failures += 1
                    logger.error("Cannot open lab '%s': %s", target, exc)
                    break
                except Exception as exc:
                    failures += 1
                    logger.exception("Could not open queued lab '%s': %s", target, exc)
                    if args.stop_on_error:
                        break

    logger.info("Batch finished (failures=%d).", failures)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

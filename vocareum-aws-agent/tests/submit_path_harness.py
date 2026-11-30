#!/usr/bin/env python3
"""End-to-end proof that a failing lab task still reaches the Vocareum Submit click.

This drives the real ``main.process_vocareum_page()`` with:
  * a stub Ollama-compatible HTTP model (so the real ``LLMClient`` ollama path runs),
  * a fake Vocareum controller (no Canvas, no live lab, no credentials),
  * one AWS CLI task that fails, one UI task whose planning call errors, and one UI task that passes.

It writes to a temporary results file, so the repository's ``results.json`` is untouched.

Run with:
    ./.venv/bin/python vocareum-aws-agent/tests/submit_path_harness.py
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

import main as agent_main  # noqa: E402
from config import AgentConfig, setup_logging  # noqa: E402
from narrator import Narrator  # noqa: E402
from vocareum_controller import AWSCredentials  # noqa: E402

PLAN = {
    "lab_title": "186-[JAWS]-Lab - Monitoring Infrastructure",
    "summary": "Harness plan: failing CLI task, failing UI task, passing UI task.",
    "aws_region": "us-west-2",
    "tasks": [
        {
            "id": "task_1",
            "title": "Enable detailed monitoring",
            "description": "Turn on detailed monitoring for the lab instance.",
            "execution_mode": "aws_cli",
            "aws_cli_commands": [
                "aws ec2 monitor-instances --instance-ids i-0123456789abcdef0 --output json"
            ],
            "verification_command": "aws ec2 describe-instances --output json",
        },
        {
            "id": "task_2",
            "title": "Install the CloudWatch agent",
            "description": "Run the Systems Manager document against the instance.",
            "execution_mode": "console_ui",
            "ui_fallback_steps": ["Open Systems Manager", "Run Command"],
        },
        {
            "id": "task_3",
            "title": "Create a CPUUtilization alarm",
            "description": "Alarm above 70 percent for five minutes.",
            "execution_mode": "console_ui",
            "ui_fallback_steps": ["Open CloudWatch", "Create alarm"],
        },
    ],
}

UI_ACTIONS = {
    "task_1": {"action": "fail", "reason": "Instance is not in a running state for detailed monitoring."},
    "task_2": "http_500",
    "task_3": {"action": "done", "reason": "CPUUtilization alarm created."},
}


class StubModelHandler(BaseHTTPRequestHandler):
    """Minimal Ollama /api/chat implementation that answers the agent's two prompts."""

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - keep the harness quiet
        return

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length) or b"{}")
        messages = payload.get("messages") or []
        system = str(messages[0].get("content", "")) if messages else ""
        user = str(messages[1].get("content", "")) if len(messages) > 1 else ""

        if "Principal AWS Cloud" in system:
            self._reply(200, {"message": {"content": json.dumps(PLAN)}})
            return

        if "You drive Playwright" in system:
            task_id = next((key for key in UI_ACTIONS if f'"id": "{key}"' in user), "")
            action = UI_ACTIONS.get(task_id)
            if action == "http_500":
                self._reply(500, {"error": "internal harness error"})
                return
            self._reply(200, {"message": {"content": json.dumps(action or {"action": "fail", "reason": "unknown task"})}})
            return

        self._reply(404, {"error": "unexpected prompt"})

    def _reply(self, status: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class FakePage:
    """Stands in for the Vocareum tab and the AWS Console tab."""

    def __init__(self, url: str = "https://labs.vocareum.com/main/main.php?asnid=5826401") -> None:
        self.url = url
        self.closed = False

    def is_closed(self) -> bool:
        return self.closed

    def bring_to_front(self) -> None:
        return None

    def wait_for_load_state(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def wait_for_timeout(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def evaluate(self, *_args: Any, **_kwargs: Any) -> list[Any]:
        return []


class FakeVocareumController:
    """Records start/credential/submit calls instead of touching Canvas or Vocareum."""

    submit_calls: list[bool] = []

    def __init__(self, page: Any, context: Any, config: AgentConfig, narrator: Any = None) -> None:
        self.page = page
        self.config = config
        self.narrator = narrator

    def inspect_dom(self) -> None:
        return None

    def is_lab_already_submitted(self) -> None:
        return None

    def start_lab(self) -> bool:
        return True

    def extract_instructions(self) -> str:
        return "# Monitoring Infrastructure\n\n## Task 1: Enable detailed monitoring\n..."

    def extract_aws_credentials(self) -> AWSCredentials:
        return AWSCredentials(
            access_key_id="ASIAHARNESSKEY1234567",
            secret_access_key="harnessSecretKeyValue0123456789abcdefghij",
            session_token="harnessSessionTokenValue0123456789",
            region="us-west-2",
        )

    def open_aws_console(self) -> FakePage:
        return FakePage("https://us-west-2.console.aws.amazon.com/console/home")

    def submit_lab(self, confirm_submit: bool = False) -> dict[str, Any]:
        FakeVocareumController.submit_calls.append(True)
        return {"submitted": True, "passed": True, "score": 1.0, "max_score": 1.0, "raw": "1/1"}


class FakeBrowser:
    """Stands in for BrowserManager so no Chromium or saved profile is used."""

    def __init__(self) -> None:
        self.context = None
        self.aws_console_page = None
        self.tabs_closed = False

    def capture_screenshot(self, _page: Any, _label: str) -> None:
        return None

    def close_lab_tabs(self) -> None:
        self.tabs_closed = True


def build_config(workdir: Path, port: int) -> AgentConfig:
    env_file = workdir / ".env"
    env_file.write_text(
        f"LLM_PROVIDER=ollama\nLLM_MODEL=harness-stub\nOLLAMA_BASE_URL=http://127.0.0.1:{port}\n"
        "VOICE_ENABLED=false\n",
        encoding="utf-8",
    )
    os.environ["LOGS_DIR"] = str(workdir / "logs")
    os.environ["RESULTS_FILE"] = str(workdir / "results.json")
    os.environ["SCREENSHOTS_DIR"] = str(workdir / "screenshots")
    os.environ["BROWSER_SESSION_DIR"] = str(workdir / "browser_session")
    for stale in ("GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        os.environ.pop(stale, None)
    return AgentConfig.from_env(env_path=env_file, voice_enabled=False)


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        server = ThreadingHTTPServer(("127.0.0.1", 0), StubModelHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]

        try:
            config = build_config(workdir, port)
            logger = setup_logging(config.logs_dir)
            args = argparse.Namespace(
                dry_run=False,
                skip_submit=False,
                submit_with_failures=True,
                confirm_submit=False,
                inspect_dom=False,
                force_rerun=False,
            )
            browser = FakeBrowser()
            original_controller = agent_main.VocareumController
            agent_main.VocareumController = FakeVocareumController  # type: ignore[assignment]
            try:
                ok = agent_main.process_vocareum_page(
                    FakePage(),
                    PLAN["lab_title"],
                    args,
                    config,
                    browser,  # type: ignore[arg-type]
                    Narrator(enabled=False),
                    logger,
                )
            finally:
                agent_main.VocareumController = original_controller  # type: ignore[assignment]
        finally:
            server.shutdown()
            server.server_close()

        results_path = config.results_file
        records = json.loads(results_path.read_text(encoding="utf-8")) if results_path.exists() else []
        record = records[0] if records else {}
        task_statuses = [task.get("status") for task in record.get("tasks", [])]
        submit_invoked = bool(FakeVocareumController.submit_calls)

        print("\n================ HARNESS EVIDENCE ================")
        print(f"process_vocareum_page returned: {ok}")
        print(f"task statuses (in execution order): {task_statuses}")
        print(f"run status: {record.get('status')}")
        print(f"submit_lab() invoked: {submit_invoked}")
        print(f"submission recorded: {json.dumps(record.get('submission'))}")
        print(f"tabs cleaned up after submit: {browser.tabs_closed}")
        print(f"results file: {results_path}")
        print("results.json excerpt:")
        print(json.dumps(records, indent=2)[:2600])

        failures = [task for task in record.get("tasks", []) if task.get("status") != "passed"]
        checks = {
            "one task failed": "failed" in task_statuses,
            "later task still ran and passed": task_statuses[-1] == "passed",
            "run reached submit": record.get("status") == "submitted",
            "submit_lab() called exactly once": len(FakeVocareumController.submit_calls) == 1,
            "grade recorded": (record.get("submission") or {}).get("passed") is True,
            "process returned True": ok is True,
            "failure details captured": all(task.get("details") for task in failures),
        }
        print("checks:")
        for name, passed in checks.items():
            print(f"  [{'PASS' if passed else 'FAIL'}] {name}")
        verdict = all(checks.values())
        print(f"HARNESS {'PASS' if verdict else 'FAIL'}")
        return 0 if verdict else 1


if __name__ == "__main__":
    raise SystemExit(main())

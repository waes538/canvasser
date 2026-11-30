from __future__ import annotations

import argparse
import contextlib
import io
import json
import logging
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

import browser_manager as browser_manager_module  # noqa: E402
import lab_solver as lab_solver_module  # noqa: E402
import main as agent_main  # noqa: E402
import run_lab as run_lab_launcher  # noqa: E402
from config import AgentConfig, setup_logging  # noqa: E402
from narrator import Narrator  # noqa: E402
from vocareum_controller import (  # noqa: E402
    AWSCredentials,
    VocareumController,
    html_to_clean_markdown,
    parse_aws_credentials,
    parse_grade_output,
)
from lab_solver import (  # noqa: E402
    ExecutionPlan,
    LabSolver,
    LabTask,
    LLMClient,
    LLMConfigurationError,
    extract_json_payload,
    parse_execution_plan,
    resolve_lab_region,
    retry_on_transient,
    verify_aws_identity,
)


CONFIG_ENV_KEYS = (
    "LOGS_DIR",
    "RESULTS_FILE",
    "SCREENSHOTS_DIR",
    "BROWSER_SESSION_DIR",
    "LLM_PROVIDER",
    "LLM_MODEL",
    "OLLAMA_BASE_URL",
    "GEMINI_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
)


@contextlib.contextmanager
def temp_agent_config(
    provider: str = "gemini",
    key: str = "AIzaSyTestKeyForUnitTests0123456789",
    extra_env: dict | None = None,
):
    """Yields an AgentConfig whose logs/results/screenshots land in a throwaway directory."""
    saved = {name: os.environ.get(name) for name in CONFIG_ENV_KEYS}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            env_file = workdir / ".env"
            extra = "".join(f"{name}={value}\n" for name, value in (extra_env or {}).items())
            env_file.write_text(
                f"LLM_PROVIDER={provider}\nGEMINI_API_KEY={key}\nVOICE_ENABLED=false\n{extra}",
                encoding="utf-8",
            )
            os.environ["LOGS_DIR"] = str(workdir / "logs")
            os.environ["RESULTS_FILE"] = str(workdir / "results.json")
            os.environ["SCREENSHOTS_DIR"] = str(workdir / "screenshots")
            os.environ["BROWSER_SESSION_DIR"] = str(workdir / "browser_session")
            for stale in ("LLM_MODEL", "OLLAMA_BASE_URL", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
                os.environ.pop(stale, None)
            yield AgentConfig.from_env(env_path=env_file, voice_enabled=False), workdir
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


class FakeConsolePage:
    """Minimal Playwright page double for the AWS Console UI fallback."""

    url = "https://us-west-2.console.aws.amazon.com/console/home"

    def bring_to_front(self) -> None:
        return None

    def wait_for_load_state(self, *_args, **_kwargs) -> None:
        return None

    def wait_for_timeout(self, *_args, **_kwargs) -> None:
        return None

    def evaluate(self, *_args, **_kwargs) -> list:
        return []

    def is_closed(self) -> bool:
        return False


class FakeItem:
    """Stand-in for a Playwright locator item, including input values."""

    def __init__(self, text: str = "", value: str = "", visible: bool = True) -> None:
        self._text = text
        self._value = value
        self._visible = visible

    def is_visible(self) -> bool:
        return self._visible

    def inner_text(self, timeout: int | None = None) -> str:
        return self._text

    def input_value(self, timeout: int | None = None) -> str:
        return self._value


class FakeLocatorList:
    def __init__(self, items: list[FakeItem]) -> None:
        self._items = items

    def count(self) -> int:
        return len(self._items)

    def nth(self, index: int) -> FakeItem:
        return self._items[index]

    @property
    def first(self) -> FakeItem:
        return self._items[0]

    def inner_text(self, timeout: int | None = None) -> str:
        return self._items[0].inner_text(timeout) if self._items else ""


class LabeledFrame:
    """Frame double that answers accessibility-by-role and by-text lookups."""

    def __init__(
        self,
        by_role: dict | None = None,
        by_text: dict | None = None,
        panel_after_click: str = "Cloud Access AWS CLI: Show SSH key Show",
    ) -> None:
        self._by_role = by_role or {}
        self._by_text = by_text or {}
        self.panel_after_click = panel_after_click
        self.panel_open = False
        self.page = mock.Mock()
        self.url = "https://labs.vocareum.com/main/main.php?m=clabide&mode=s"

    def mark_open(self, *_args, **_kwargs) -> None:
        self.panel_open = True

    @staticmethod
    def _key(name: object) -> str:
        return getattr(name, "pattern", str(name))

    def get_by_role(self, role: str, name: object = None) -> FakeLocatorList:
        return FakeLocatorList(self._by_role.get((role, self._key(name)), []))

    def get_by_text(self, pattern: object) -> FakeLocatorList:
        return FakeLocatorList(self._by_text.get(self._key(pattern), []))

    def locator(self, selector: str) -> FakeLocatorList:
        if selector == "body" and self.panel_open:
            return FakeLocatorList([FakeItem(text=self.panel_after_click)])
        return FakeLocatorList([])


class FakeFrameBySelector:
    def __init__(self, mapping: dict[str, list[FakeItem]]) -> None:
        self._mapping = mapping

    def locator(self, selector: str) -> FakeLocatorList:
        return FakeLocatorList(self._mapping.get(selector, []))

    def get_by_role(self, role: str, name: object = None) -> FakeLocatorList:
        return FakeLocatorList([])


class FakePlanLLM:
    """Returns a fixed plan, and drives the UI fallback without any network call."""

    def __init__(self, plan: dict, passing_task_ids: set[str]) -> None:
        self.plan = plan
        self.passing_task_ids = passing_task_ids

    def check_credentials(self) -> None:
        return None

    def generate_json(self, system_prompt: str, user_prompt: str, json_schema=None) -> str:
        if "You drive Playwright" in system_prompt:
            passing = any(f'"id": "{task_id}"' in user_prompt for task_id in self.passing_task_ids)
            return json.dumps({"action": "done" if passing else "fail", "reason": "fake console step"})
        return json.dumps(self.plan)


class CoreLogicTests(unittest.TestCase):
    def test_parse_aws_credentials_ini_format(self) -> None:
        raw = """
        [default]
        aws_access_key_id=ASIATESTKEY123456789
        aws_secret_access_key=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY
        aws_session_token=FwoGZXIvYXdzEBYaDHExampleSessionTokenValueLongEnoughToMatchPattern1234567890==
        region=us-west-2
        """
        creds = parse_aws_credentials(raw)
        self.assertEqual(creds.access_key_id, "ASIATESTKEY123456789")
        self.assertEqual(creds.secret_access_key, "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY")
        self.assertTrue(creds.session_token.startswith("FwoGZXIvYXdz"))
        self.assertEqual(creds.region, "us-west-2")

    def test_parse_aws_credentials_missing_raises(self) -> None:
        with self.assertRaises(ValueError):
            parse_aws_credentials("aws_access_key_id=ASIATESTKEY123456789")

    def test_html_to_clean_markdown_strips_scripts(self) -> None:
        html = """
        <div>
          <script>alert('xss')</script>
          <style>.x{color:red}</style>
          <h1>Task 1: Migrate to Amazon RDS</h1>
          <p>Create a <strong>MySQL</strong> DB instance.</p>
          <ul><li>DB Identifier: <code>lab-db</code></li></ul>
        </div>
        """
        md_text = html_to_clean_markdown(html)
        self.assertNotIn("alert", md_text)
        self.assertIn("# Task 1: Migrate to Amazon RDS", md_text)
        self.assertIn("`lab-db`", md_text)

    def test_parse_grade_output(self) -> None:
        res = parse_grade_output("Grading complete. Score: 100 / 100. All checks passed.")
        self.assertEqual(res["score"], 100.0)
        self.assertEqual(res["max_score"], 100.0)
        self.assertTrue(res["passed"])

    def test_extract_json_and_plan_with_rationale(self) -> None:
        fenced = """Here is your plan:
        ```json
        {
          "lab_title": "179-[JAWS]-Activity - Migrate to Amazon RDS",
          "summary": "Provision RDS and migrate data",
          "aws_region": "us-east-1",
          "tasks": [
            {
              "id": "task_1",
              "title": "Describe VPC",
              "description": "Find lab VPC",
              "rationale": "We need the lab VPC ID before provisioning security groups and DB subnet groups.",
              "execution_mode": "aws_cli",
              "aws_cli_commands": ["aws ec2 describe-vpcs --output json"],
              "verification_command": "aws ec2 describe-vpcs --query 'Vpcs[0].VpcId' --output text",
              "expected_condition": "Non-empty VPC ID",
              "ui_fallback_steps": ["Open VPC Console"]
            }
          ]
        }
        ```
        """
        payload = extract_json_payload(fenced)
        self.assertEqual(payload["aws_region"], "us-east-1")
        plan = parse_execution_plan(fenced)
        self.assertEqual(len(plan.tasks), 1)
        self.assertEqual(plan.tasks[0].id, "task_1")
        self.assertIn("lab VPC ID", plan.tasks[0].rationale)

    def test_retry_on_transient_recovers(self) -> None:
        attempts = {"count": 0}

        @retry_on_transient(max_attempts=3, initial_delay=0.01, backoff=1.0)
        def flaky() -> str:
            attempts["count"] += 1
            if attempts["count"] < 3:
                raise TimeoutError("temporary timeout")
            return "ok"

        self.assertEqual(flaky(), "ok")
        self.assertEqual(attempts["count"], 3)

    def test_config_defaults_and_voice_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "GEMINI_API_KEY=test-key\nVOICE_ENABLED=false\nVOICE_RATE=210\nVOICE_NAME=Samantha\n",
                encoding="utf-8",
            )
            old_env = {k: os.environ.pop(k, None) for k in ("LLM_PROVIDER", "LLM_MODEL", "GEMINI_API_KEY", "VOICE_ENABLED", "VOICE_RATE", "VOICE_NAME")}
            try:
                cfg = AgentConfig.from_env(env_path=env_file)
                # Default is local: a stray cloud key must not switch the provider on its own.
                self.assertEqual(cfg.llm_provider, "ollama")
                self.assertEqual(cfg.llm_model, "qwen2.5-coder:7b")
                self.assertEqual(cfg.gemini_api_key, "test-key")
                self.assertFalse(cfg.voice_enabled)
                self.assertEqual(cfg.voice_rate, 210)
                self.assertEqual(cfg.voice_name, "Samantha")

                cfg_override = AgentConfig.from_env(env_path=env_file, voice_enabled=True)
                self.assertTrue(cfg_override.voice_enabled)
            finally:
                for k, v in old_env.items():
                    if v is not None:
                        os.environ[k] = v

    def test_narrator_non_blocking_queue(self) -> None:
        spoken: list[str] = []
        done_event = threading.Event()

        def slow_speaker(text: str) -> None:
            time.sleep(0.15)
            spoken.append(text)
            if len(spoken) == 2:
                done_event.set()

        with Narrator(enabled=True, rate=190, speak_fn=slow_speaker) as narrator:
            t0 = time.monotonic()
            narrator.say("Creating security group", "RDS requires inbound MySQL port 3306 access")
            narrator.say("Launching RDS instance", "The lab evaluates the migrated database state")
            enqueue_elapsed = time.monotonic() - t0

            # Enqueueing must return nearly instantaneously without waiting for 0.30s playback
            self.assertLess(enqueue_elapsed, 0.05)
            self.assertTrue(done_event.wait(timeout=2.0))

        self.assertEqual(len(spoken), 2)
        self.assertIn("Creating security group. Why: RDS requires inbound MySQL port 3306 access", spoken[0])
        self.assertIn("Launching RDS instance. Why: The lab evaluates the migrated database state", spoken[1])

    def test_missing_gemini_key_fails_before_any_network_call(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text("LLM_PROVIDER=gemini\nGEMINI_API_KEY=\n", encoding="utf-8")
            old_env = {k: os.environ.pop(k, None) for k in ("LLM_PROVIDER", "LLM_MODEL", "GEMINI_API_KEY")}
            try:
                cfg = AgentConfig.from_env(env_path=env_file, voice_enabled=False)
                with self.assertRaises(LLMConfigurationError) as ctx:
                    LLMClient(cfg).generate_json("system", "user")
                self.assertIn("GEMINI_API_KEY", str(ctx.exception))
                with self.assertRaises(LLMConfigurationError):
                    LLMClient(cfg).check_credentials()
            finally:
                for k, v in old_env.items():
                    if v is not None:
                        os.environ[k] = v

    def test_oauth_access_token_is_rejected_as_a_gemini_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "LLM_PROVIDER=gemini\nGEMINI_API_KEY=ya29.a0AfH6SMBexample-access-token\n",
                encoding="utf-8",
            )
            old_env = {k: os.environ.pop(k, None) for k in ("LLM_PROVIDER", "LLM_MODEL", "GEMINI_API_KEY")}
            try:
                cfg = AgentConfig.from_env(env_path=env_file, voice_enabled=False)
                with self.assertRaises(LLMConfigurationError) as ctx:
                    LLMClient(cfg).check_credentials()
                message = str(ctx.exception)
                self.assertIn("OAuth access token", message)
                self.assertIn("AIza", message)
            finally:
                for k, v in old_env.items():
                    if v is not None:
                        os.environ[k] = v

    def test_execute_plan_records_failure_instead_of_aborting_when_fallback_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text("GEMINI_API_KEY=AIzaSyTestKeyForUnitTests0123456789\n", encoding="utf-8")
            old_env = {k: os.environ.pop(k, None) for k in ("LLM_PROVIDER", "LLM_MODEL", "GEMINI_API_KEY", "VOICE_ENABLED")}
            try:
                cfg = AgentConfig.from_env(env_path=env_file, voice_enabled=False)
                solver = LabSolver(cfg, llm_client=LLMClient(cfg), narrator=Narrator(enabled=False))

                def broken_fallback(*_args, **_kwargs):
                    raise RuntimeError("provider returned 401 UNAUTHENTICATED")

                solver._execute_console_ui_fallback = broken_fallback  # type: ignore[method-assign]
                plan = ExecutionPlan(
                    lab_title="Monitoring Infrastructure",
                    summary="Two UI tasks",
                    tasks=[
                        LabTask(id="task_1", title="Open CloudWatch", description="d", execution_mode="console_ui"),
                        LabTask(id="task_2", title="Create alarm", description="d", execution_mode="console_ui"),
                    ],
                )
                creds = AWSCredentials("ASIAFAKEEXAMPLEKEY", "fakeSecretExampleKeyForUnitTests", "", "us-east-1")
                results = solver.execute_plan(plan, creds)

                self.assertEqual([r["status"] for r in results], ["failed", "failed"])
                self.assertIn("ui_fallback_error", results[0]["details"])
            finally:
                for k, v in old_env.items():
                    if v is not None:
                        os.environ[k] = v

    def test_execute_plan_survives_boto3_session_failure(self) -> None:
        with temp_agent_config() as (cfg, _workdir):
            solver = LabSolver(cfg, llm_client=LLMClient(cfg), narrator=Narrator(enabled=False))
            solver._execute_console_ui_fallback = lambda _page, _task: (True, "done")  # type: ignore[method-assign]
            plan = ExecutionPlan(
                lab_title="Session failure",
                summary="s",
                tasks=[LabTask(id="task_1", title="t", description="d", execution_mode="console_ui")],
            )
            creds = AWSCredentials("ASIAFAKEEXAMPLEKEY", "fakeSecretExampleKeyForUnitTests", "", "not-a-real-region")
            with mock.patch.object(lab_solver_module.boto3, "Session", side_effect=RuntimeError("bad region")):
                results = solver.execute_plan(plan, creds)
            self.assertEqual([r["status"] for r in results], ["passed"])

    def test_execute_plan_survives_checkpoint_write_failure(self) -> None:
        with temp_agent_config() as (cfg, workdir):
            solver = LabSolver(cfg, llm_client=LLMClient(cfg), narrator=Narrator(enabled=False))
            solver._execute_console_ui_fallback = lambda _page, _task: (True, "done")  # type: ignore[method-assign]
            plan = ExecutionPlan(
                lab_title="Checkpoint failure",
                summary="s",
                tasks=[LabTask(id="task_1", title="t", description="d", execution_mode="console_ui")],
            )
            blocker = workdir / "blocker"
            blocker.write_text("not a directory", encoding="utf-8")
            creds = AWSCredentials("ASIAFAKEEXAMPLEKEY", "fakeSecretExampleKeyForUnitTests", "", "us-east-1")
            results = solver.execute_plan(plan, creds, checkpoint_file=blocker / "checkpoints.json", lab_key="lab")
            self.assertEqual([r["status"] for r in results], ["passed"])

    def test_process_vocareum_page_keeps_the_lab_open_when_a_task_fails(self) -> None:
        plan = {
            "lab_title": "Monitoring Infrastructure",
            "summary": "two UI tasks",
            "aws_region": "us-west-2",
            "tasks": [
                {"id": "task_1", "title": "Fail this one", "description": "d", "execution_mode": "console_ui"},
                {"id": "task_2", "title": "Pass this one", "description": "d", "execution_mode": "console_ui"},
            ],
        }
        submitted: list[bool] = []

        class FakeVocareum:
            def __init__(self, *_args, **_kwargs) -> None:
                pass

            def is_lab_already_submitted(self):
                return None

            def start_lab(self) -> bool:
                return True

            def extract_instructions(self) -> str:
                return "# Monitoring Infrastructure"

            def extract_aws_credentials(self) -> AWSCredentials:
                return AWSCredentials("ASIAFAKEEXAMPLEKEY", "fakeSecretExampleKeyForUnitTests", "", "us-west-2")

            def open_aws_console(self):
                return FakeConsolePage()

            def submit_lab(self, confirm_submit: bool = False) -> dict:
                submitted.append(True)
                return {"submitted": True, "passed": True, "score": 1.0, "max_score": 1.0, "raw": "1/1"}

        class FakeBrowser:
            context = None
            aws_console_page = None

            def capture_screenshot(self, *_args):
                return None

            def close_lab_tabs(self) -> None:
                pass

        class FakeVocPage:
            url = "https://labs.vocareum.com/main/main.php?asnid=5826401"

            def is_closed(self) -> bool:
                return False

        args = argparse.Namespace(
            dry_run=False,
            skip_submit=False,
            confirm_submit=False,
            inspect_dom=False,
            force_rerun=False,
            submit_with_failures=False,
        )
        with temp_agent_config() as (cfg, _workdir):
            logger = setup_logging(cfg.logs_dir)
            fake_llm = FakePlanLLM(plan, passing_task_ids={"task_2"})
            with mock.patch.object(agent_main, "VocareumController", FakeVocareum), mock.patch.object(
                agent_main,
                "LabSolver",
                lambda config, narrator=None: LabSolver(config, llm_client=fake_llm, narrator=narrator),
            ):
                ok = agent_main.process_vocareum_page(
                    FakeVocPage(),  # type: ignore[arg-type]
                    "Monitoring Infrastructure",
                    args,
                    cfg,
                    FakeBrowser(),  # type: ignore[arg-type]
                    Narrator(enabled=False),
                    logger,
                )

            self.assertTrue(ok)
            # A failed task must not spend an attempt on a grade that cannot teach anything.
            self.assertEqual(submitted, [])
            record = json.loads(cfg.results_file.read_text(encoding="utf-8"))[0]
            self.assertEqual([task["status"] for task in record["tasks"]], ["failed", "passed"])
            self.assertEqual(record["status"], "not_submitted_tasks_failed")
            self.assertEqual(len(record["failures"]), 1)
            self.assertIn("Fail this one", record["failures"][0])

    def test_process_vocareum_page_records_failure_when_page_and_screenshot_break(self) -> None:
        class BrokenVocareum:
            def __init__(self, *_args, **_kwargs) -> None:
                pass

            def is_lab_already_submitted(self):
                return None

            def start_lab(self) -> bool:
                raise RuntimeError("Could not locate 'Start Lab' button in Vocareum frames.")

        class BrokenBrowser:
            context = None
            aws_console_page = None

            def capture_screenshot(self, *_args):
                raise RuntimeError("Target page, context or browser has been closed")

            def close_lab_tabs(self) -> None:
                raise RuntimeError("context closed")

        class ClosedPage:
            @property
            def url(self) -> str:
                raise RuntimeError("Target page has been closed")

            def is_closed(self) -> bool:
                return True

        args = argparse.Namespace(
            dry_run=False,
            skip_submit=False,
            confirm_submit=False,
            inspect_dom=False,
            force_rerun=False,
            submit_with_failures=False,
        )
        with temp_agent_config() as (cfg, _workdir):
            logger = setup_logging(cfg.logs_dir)
            with mock.patch.object(agent_main, "VocareumController", BrokenVocareum):
                ok = agent_main.process_vocareum_page(
                    ClosedPage(),  # type: ignore[arg-type]
                    "Monitoring Infrastructure",
                    args,
                    cfg,
                    BrokenBrowser(),  # type: ignore[arg-type]
                    Narrator(enabled=False),
                    logger,
                )

            self.assertFalse(ok)
            record = json.loads(cfg.results_file.read_text(encoding="utf-8"))[0]
            self.assertEqual(record["status"], "failed")
            self.assertIn("Start Lab", record["error"])
            self.assertEqual(record["vocareum_url"], "")

    @staticmethod
    def _capture_logger(stream: io.StringIO) -> logging.Logger:
        logger = logging.getLogger("vocareum_agent.handoff_test")
        logger.handlers.clear()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
        return logger

    def test_handoff_command_fails_cleanly_without_an_llm_key(self) -> None:
        stream = io.StringIO()
        logger = self._capture_logger(stream)
        with temp_agent_config(key="") as (cfg, workdir):
            del cfg
            argv = [
                "run_lab.py",
                "--labs",
                "186-[JAWS]-Lab - Monitoring Infrastructure",
                "--narrate",
            ]
            with mock.patch.object(sys, "argv", argv), mock.patch.object(
                agent_main, "setup_logging", lambda _logs_dir: logger
            ), mock.patch.object(agent_main, "BrowserManager") as browser_cls:
                exit_code = run_lab_launcher.main()

            output = stream.getvalue()
            self.assertEqual(exit_code, 2)
            self.assertIn("Cannot plan lab tasks", output)
            self.assertIn("GEMINI_API_KEY", output)
            self.assertIn("AIza", output)
            self.assertNotIn("Traceback", output)
            self.assertNotIn("Invalid configuration", output)
            browser_cls.assert_not_called()
            self.assertFalse((workdir / "results.json").exists())

    def test_run_lab_forwards_narration_to_main(self) -> None:
        """main.py's --narrate defaults to False, so the flag must be passed explicitly."""
        seen: dict[str, list[str]] = {}

        def fake_main() -> int:
            seen["argv"] = list(sys.argv)
            return 0

        with mock.patch.object(sys, "argv", ["run_lab.py", "--labs", "174"]), mock.patch.object(
            run_lab_launcher, "_main", fake_main
        ):
            self.assertEqual(run_lab_launcher.main(), 0)
        self.assertIn("--narrate", seen["argv"])

    def test_run_lab_forwards_no_narrate(self) -> None:
        seen: dict[str, list[str]] = {}

        def fake_main() -> int:
            seen["argv"] = list(sys.argv)
            return 0

        with mock.patch.object(sys, "argv", ["run_lab.py", "--labs", "174", "--no-narrate"]), mock.patch.object(
            run_lab_launcher, "_main", fake_main
        ):
            self.assertEqual(run_lab_launcher.main(), 0)
        self.assertIn("--no-narrate", seen["argv"])
        self.assertNotIn("--narrate", seen["argv"])

    def test_solver_announces_each_task_with_position(self) -> None:
        """A run should print numbered step lines, not only timestamped log records."""
        buffer = io.StringIO()
        with temp_agent_config() as (cfg, _workdir):
            solver = LabSolver(cfg, llm_client=LLMClient(cfg), narrator=Narrator(enabled=False))
            task = LabTask(
                id="1",
                title="Create the bucket",
                description="d",
                rationale="r",
                execution_mode="aws_cli",
                aws_cli_commands=[],
                boto3_calls=[],
            )
            plan = ExecutionPlan(lab_title="Demo lab", tasks=[task], summary="s")
            creds = AWSCredentials("AKIAIOSFODNN7EXAMPLE", "secret", "token", "us-west-2")
            with mock.patch("sys.stdout", buffer), mock.patch.object(
                solver, "_verify_task", return_value=(True, "ok")
            ):
                solver.execute_plan(plan, creds)
        output = buffer.getvalue()
        self.assertIn("[1/1] Create the bucket", output)

    def test_handoff_command_reports_a_bad_numeric_setting_cleanly(self) -> None:
        stream = io.StringIO()
        logger = self._capture_logger(stream)
        with temp_agent_config() as (_cfg, workdir):
            # Set the bad value only after the fixture config exists; AgentConfig.from_env
            # inside main() is the code under test here.
            saved_rate = os.environ.get("VOICE_RATE")
            os.environ["VOICE_RATE"] = "fast"
            try:
                argv = ["run_lab.py", "--labs", "186-[JAWS]"]
                stderr = io.StringIO()
                with mock.patch.object(sys, "argv", argv), mock.patch.object(
                    agent_main, "setup_logging", lambda _logs_dir: logger
                ), mock.patch.object(agent_main, "BrowserManager") as browser_cls, contextlib.redirect_stderr(stderr):
                    exit_code = run_lab_launcher.main()
            finally:
                if saved_rate is None:
                    os.environ.pop("VOICE_RATE", None)
                else:
                    os.environ["VOICE_RATE"] = saved_rate

            self.assertEqual(exit_code, 2)
            self.assertIn("VOICE_RATE", stderr.getvalue())
            self.assertIn("Invalid configuration", stderr.getvalue())
            self.assertNotIn("Traceback", stderr.getvalue())
            browser_cls.assert_not_called()
            self.assertFalse((workdir / "results.json").exists())

    def test_checkpoint_keys_survive_replanning(self) -> None:
        """A re-planned lab renumbers tasks; a resumed run must still skip finished work."""
        with temp_agent_config() as (cfg, workdir):
            solver = LabSolver(cfg)
            first = LabTask(
                id="task_1",
                title="Enable versioning",
                description="Turn on bucket versioning.",
                aws_cli_commands=["aws s3api put-bucket-versioning --bucket lab-bucket"],
                verification_command="aws s3api get-bucket-versioning --bucket lab-bucket",
            )
            checkpoint = workdir / "checkpoints.json"
            solver._save_checkpoint(checkpoint, "Lab", solver._task_key(first))

            replanned = first.model_copy(update={"id": "task_7"})
            plan = ExecutionPlan(lab_title="Lab", summary="s", tasks=[replanned])
            creds = AWSCredentials(access_key_id="AKIAIOSFODNN7EXAMPLE", secret_access_key="secret")
            results = solver.execute_plan(plan, creds, checkpoint_file=checkpoint, lab_key="Lab")

        self.assertEqual(results[0]["status"], "passed")
        self.assertEqual(results[0]["details"], "Resumed from checkpoint.")

    def test_checkpoint_key_changes_when_the_task_changes(self) -> None:
        base = LabTask(id="task_1", title="Enable versioning", description="d")
        renamed = base.model_copy(update={"id": "task_1", "title": "Enable encryption"})
        rekeyed = base.model_copy(update={"id": "task_9"})
        self.assertNotEqual(LabSolver._task_key(base), LabSolver._task_key(renamed))
        self.assertEqual(LabSolver._task_key(base), LabSolver._task_key(rekeyed))

    def test_ollama_falls_back_to_plain_json_when_schema_is_rejected(self) -> None:
        with temp_agent_config(provider="ollama") as (cfg, _workdir):
            rejected = mock.Mock(status_code=400, text='{"error":"format must be json"}')
            accepted = mock.Mock(status_code=200)
            accepted.json.return_value = {"message": {"content": "{}"}}
            accepted.raise_for_status.return_value = None
            with mock.patch("httpx.post", side_effect=[rejected, accepted]) as post:
                text = LLMClient(cfg).generate_json("system", "user", json_schema={"type": "object"})

            self.assertEqual(text, "{}")
            self.assertEqual(post.call_count, 2)
            self.assertEqual(post.call_args_list[1].kwargs["json"]["format"], "json")

    def test_lab_region_follows_a_single_region_in_the_instructions(self) -> None:
        stream = io.StringIO()
        logger = self._capture_logger(stream)
        self.assertEqual(
            resolve_lab_region("Launch the instance in us-west-2.", "us-east-1", logger),
            "us-west-2",
        )
        # Several regions mentioned: do not guess, keep the session region.
        self.assertEqual(
            resolve_lab_region("Replicate us-east-1 to eu-west-1.", "us-east-1", logger),
            "us-east-1",
        )

    def test_aws_identity_failure_only_warns(self) -> None:
        stream = io.StringIO()
        logger = self._capture_logger(stream)
        creds = AWSCredentials(access_key_id="AKIAIOSFODNN7EXAMPLE", secret_access_key="secret")
        with mock.patch.object(lab_solver_module.boto3, "Session", side_effect=RuntimeError("InvalidClientTokenId")):
            self.assertFalse(verify_aws_identity(creds, logger))
        self.assertIn("did not authenticate", stream.getvalue())

    def test_ollama_missing_model_reports_pull_instructions(self) -> None:
        with temp_agent_config(provider="ollama") as (cfg, _workdir):
            response = mock.Mock(status_code=404, text='{"error": "model not found"}')
            with mock.patch("httpx.post", return_value=response):
                with self.assertRaises(LLMConfigurationError) as ctx:
                    LLMClient(cfg).generate_json("system", "user")
        message = str(ctx.exception)
        self.assertIn("ollama pull", message)
        self.assertIn(cfg.llm_model, message)

    def test_planner_retries_once_when_the_reply_is_not_json(self) -> None:
        plan_dict = {
            "lab_title": "Lab",
            "summary": "One task",
            "aws_region": "us-east-1",
            "tasks": [{"id": "t1", "title": "Create bucket", "description": "Make it."}],
        }

        class FlakyPlanLLM:
            def __init__(self) -> None:
                self.calls = 0

            def generate_json(self, system_prompt, user_prompt, json_schema=None) -> str:
                self.calls += 1
                if self.calls == 1:
                    return "Sure! Here is your plan: {\"lab_title\": \"Lab\""
                return json.dumps(plan_dict)

            def check_credentials(self) -> None:
                return None

        with temp_agent_config() as (cfg, _workdir):
            fake = FlakyPlanLLM()
            plan = LabSolver(cfg, llm_client=fake).plan_tasks("instructions", region="us-east-1")
        self.assertEqual(fake.calls, 2)
        self.assertEqual([t.id for t in plan.tasks], ["t1"])

    def test_planner_reports_a_clear_error_when_json_stays_unusable(self) -> None:
        class BrokenPlanLLM:
            def __init__(self) -> None:
                self.calls = 0

            def generate_json(self, system_prompt, user_prompt, json_schema=None) -> str:
                self.calls += 1
                return "no json here"

            def check_credentials(self) -> None:
                return None

        with temp_agent_config() as (cfg, _workdir):
            fake = BrokenPlanLLM()
            with self.assertRaises(LLMConfigurationError) as ctx:
                LabSolver(cfg, llm_client=fake).plan_tasks("instructions", region="us-east-1")
        self.assertEqual(fake.calls, 2)
        self.assertIn("did not return a usable execution plan", str(ctx.exception))

    def test_ollama_provider_fails_fast_when_unreachable(self) -> None:
        with temp_agent_config(
            provider="ollama", extra_env={"OLLAMA_BASE_URL": "http://127.0.0.1:1"}
        ) as (cfg, workdir):
            with self.assertRaises(LLMConfigurationError) as ctx:
                LLMClient(cfg).check_credentials()
            message = str(ctx.exception)
            self.assertIn("OLLAMA_BASE_URL", message)
            self.assertIn("not answering", message)
            self.assertFalse((workdir / "results.json").exists())

    def test_headless_env_var_is_honored(self) -> None:
        saved = os.environ.get("HEADLESS")
        os.environ["HEADLESS"] = "true"
        try:
            with temp_agent_config() as (cfg, _workdir):
                self.assertTrue(cfg.headless)
        finally:
            if saved is None:
                os.environ.pop("HEADLESS", None)
            else:
                os.environ["HEADLESS"] = saved

    def test_provider_auth_rejection_fails_before_any_browser_or_lab(self) -> None:
        with temp_agent_config() as (cfg, workdir):
            response = mock.Mock(
                status_code=400,
                text='{"error": {"code": 400, "message": "API key not valid. Please pass a valid API key."}}',
            )
            with mock.patch("httpx.get", return_value=response) as probe:
                with self.assertRaises(LLMConfigurationError) as ctx:
                    LLMClient(cfg).check_credentials()

            message = str(ctx.exception)
            self.assertIn("GEMINI_API_KEY", message)
            self.assertIn("HTTP 400", message)
            self.assertIn("no lab was opened", message)
            self.assertIn("generativelanguage.googleapis.com", probe.call_args[0][0])
            self.assertFalse((workdir / "results.json").exists())

    def test_provider_auth_network_error_does_not_block_a_working_key(self) -> None:
        with temp_agent_config() as (cfg, _workdir):
            with mock.patch("httpx.get", side_effect=RuntimeError("network unreachable")):
                # A flaky network must not be mistaken for a rejected credential.
                LLMClient(cfg).check_credentials()

    def test_manual_login_gate_fails_cleanly_without_a_terminal(self) -> None:
        with temp_agent_config() as (cfg, _workdir):
            manager = browser_manager_module.BrowserManager(cfg)
            page = mock.Mock()
            page.url = "https://awsrestart.instructure.com/login/canvas"
            with mock.patch.object(browser_manager_module, "_stdin_is_interactive", return_value=False):
                with self.assertRaises(browser_manager_module.CanvasLoginRequired) as ctx:
                    manager._request_manual_login(page)

            message = str(ctx.exception)
            self.assertIn("interactive SSO/MFA login", message)
            self.assertIn("storage_state.json", message)
            page.goto.assert_not_called()

    def test_no_labs_and_no_terminal_fails_cleanly(self) -> None:
        with temp_agent_config() as (cfg, _workdir):
            manager = browser_manager_module.BrowserManager(cfg)
            with mock.patch.object(browser_manager_module, "_stdin_is_interactive", return_value=False):
                with self.assertRaises(browser_manager_module.CanvasLoginRequired) as ctx:
                    manager.prompt_unsubmitted_labs()
            self.assertIn("--labs", str(ctx.exception))

    def test_sandbox_timer_parsing(self) -> None:
        self.assertEqual(VocareumController._sandbox_timer_seconds("00:00"), 0)
        self.assertEqual(VocareumController._sandbox_timer_seconds("2:32"), 152)
        self.assertEqual(VocareumController._sandbox_timer_seconds("01:59:32"), 7172)
        self.assertIsNone(VocareumController._sandbox_timer_seconds("no timer here"))

    def test_sandbox_is_not_ready_while_the_clock_reads_zero(self) -> None:
        """00:00 means provisioning has not started; keys are not available yet."""
        frame = FakeFrameBySelector(
            {"body": [FakeItem(text="AWS 00:00 Start Lab End Lab AWS Details Details")]}
        )
        frame.url = "https://labs.vocareum.com/main/main.php?m=clabide"
        with temp_agent_config() as (cfg, _workdir):
            controller = VocareumController(mock.Mock(), None, cfg)
            with mock.patch.object(controller, "_candidate_frames", return_value=[frame]):
                self.assertFalse(controller._is_aws_sandbox_ready())

    def test_sandbox_reports_ready_from_the_start_lab_status_line(self) -> None:
        frame = FakeFrameBySelector(
            {"body": [FakeItem(text="Start Lab Region: us-west-2 Remaining session time: 00:59:59 Lab status: ready")]}
        )
        frame.url = "https://labs.vocareum.com/main/main.php?m=clabide"
        with temp_agent_config() as (cfg, _workdir):
            controller = VocareumController(mock.Mock(), None, cfg)
            with mock.patch.object(controller, "_candidate_frames", return_value=[frame]):
                self.assertTrue(controller._is_aws_sandbox_ready())

    def test_sandbox_is_not_ready_while_it_is_in_creation(self) -> None:
        frame = FakeFrameBySelector(
            {"body": [FakeItem(text="Start Lab Remaining session time: 00:59:59 Lab status: in creation")]}
        )
        frame.url = "https://labs.vocareum.com/main/main.php?m=clabide"
        with temp_agent_config() as (cfg, _workdir):
            controller = VocareumController(mock.Mock(), None, cfg)
            with mock.patch.object(controller, "_candidate_frames", return_value=[frame]):
                self.assertFalse(controller._is_aws_sandbox_ready())

    def test_sandbox_is_ready_once_the_countdown_runs(self) -> None:
        frame = FakeFrameBySelector(
            {"body": [FakeItem(text="AWS 01:59:32 End Lab AWS Details Submit")]}
        )
        frame.url = "https://labs.vocareum.com/main/main.php?m=clabide"
        with temp_agent_config() as (cfg, _workdir):
            controller = VocareumController(mock.Mock(), None, cfg)
            with mock.patch.object(controller, "_candidate_frames", return_value=[frame]):
                self.assertTrue(controller._is_aws_sandbox_ready())

    def test_aws_details_is_preferred_over_the_plain_details_button(self) -> None:
        """'Details' opens submission metadata; the keys are behind 'AWS Details'."""
        aws_item = FakeItem(text="AWS Details")
        frame = LabeledFrame(by_role={("button", r"aws\s*details"): [aws_item]})
        with temp_agent_config() as (cfg, _workdir):
            controller = VocareumController(mock.Mock(), None, cfg)
            with mock.patch.object(controller, "_candidate_frames", return_value=[frame]), mock.patch.object(
                controller, "_click_resilient", side_effect=frame.mark_open
            ) as click:
                opened = controller._open_credentials_panel()
        self.assertTrue(opened)
        self.assertIs(click.call_args[0][0], aws_item)

    def test_generic_details_is_only_used_when_no_aws_control_exists(self) -> None:
        plain = FakeItem(text="Details")
        frame = LabeledFrame(
            by_role={("button", r"^\s*details\b"): [plain]},
            panel_after_click="Submission Details Submission count: None Total allowed: 20",
        )
        with temp_agent_config() as (cfg, _workdir):
            controller = VocareumController(mock.Mock(), None, cfg)
            with mock.patch.object(controller, "_candidate_frames", return_value=[frame]), mock.patch.object(
                controller, "_click_resilient", side_effect=frame.mark_open
            ) as click:
                controller._open_credentials_panel()
        click.assert_called_once()
        self.assertIs(click.call_args[0][0], plain)

    def test_submission_details_is_rejected_as_the_credentials_panel(self) -> None:
        with temp_agent_config() as (cfg, _workdir):
            controller = VocareumController(mock.Mock(), None, cfg)
            submission = FakeFrameBySelector(
                {"body": [FakeItem(text="Details: Submission Details Submission count: None Total allowed: 20 Due date: None")]}
            )
            drawer = FakeFrameBySelector(
                {"body": [FakeItem(text="Cloud Access AWS CLI: Show Remaining session time: 02:43:46 SSH key")]}
            )
            self.assertFalse(controller._credentials_panel_visible(submission))
            self.assertTrue(controller._credentials_panel_visible(drawer))

    def test_aws_cli_show_is_clicked_by_coordinates(self) -> None:
        """The drawer has two Show buttons; only the AWS CLI row one reveals the keys."""

        class DrawerFrame:
            url = "https://labs.vocareum.com/main/main.php?m=clabide"

            def __init__(self) -> None:
                self.page = mock.Mock()

            def evaluate(self, script):
                return {"x": 120, "y": 40}

            def frame_element(self):
                raise RuntimeError("main frame has no parent element")

        frame = DrawerFrame()
        with temp_agent_config() as (cfg, _workdir):
            controller = VocareumController(mock.Mock(), None, cfg)
            with mock.patch.object(controller, "_candidate_frames", return_value=[frame]):
                self.assertTrue(controller._click_aws_cli_show())
        frame.page.mouse.click.assert_called_once_with(120.0, 40.0)

    def test_aws_cli_show_reports_false_when_no_match(self) -> None:
        class EmptyFrame:
            url = "https://labs.vocareum.com/main/main.php?m=clabide"

            def __init__(self) -> None:
                self.page = mock.Mock()

            def evaluate(self, script):
                return None

            def frame_element(self):
                return None

        with temp_agent_config() as (cfg, _workdir):
            controller = VocareumController(mock.Mock(), None, cfg)
            with mock.patch.object(controller, "_candidate_frames", return_value=[EmptyFrame()]):
                self.assertFalse(controller._click_aws_cli_show())

    def test_narrator_drops_speech_that_fell_behind_the_run(self) -> None:
        """Late speech describes a step that is no longer on screen, so it is dropped."""
        spoken: list[str] = []
        with Narrator(enabled=True, speak_fn=spoken.append, max_lag_sec=0) as narrator:
            narrator.say("Extracting temporary AWS credentials")
            narrator.flush(timeout=1.0)
        self.assertEqual(spoken, [])

    def test_narrator_clear_drops_pending_speech(self) -> None:
        gate = threading.Event()
        spoken: list[str] = []

        def speak(text: str) -> None:
            spoken.append(text)
            gate.wait(2)

        narrator = Narrator(enabled=True, speak_fn=speak)
        try:
            narrator.say("first")
            time.sleep(0.2)
            narrator.say("second")
            narrator.clear()
            gate.set()
            narrator.flush(timeout=2.0)
        finally:
            narrator.close()
        self.assertEqual(spoken, ["first"])

    def test_submission_count_marks_a_lab_as_submitted(self) -> None:
        """A completed lab can show a submission count with no score fraction anywhere."""
        frame = FakeFrameBySelector(
            {
                "body": [
                    FakeItem(
                        text="Submission count: 1 Total allowed: 20 Due date: None Total points: 100"
                    )
                ]
            }
        )
        with temp_agent_config() as (cfg, _workdir):
            controller = VocareumController(mock.Mock(), None, cfg)
            with mock.patch.object(controller, "_candidate_frames", return_value=[frame]):
                state = controller.is_lab_already_submitted()
        self.assertIsNotNone(state)
        self.assertTrue(state["already_submitted"])

    def test_none_submission_count_is_not_treated_as_submitted(self) -> None:
        frame = FakeFrameBySelector(
            {"body": [FakeItem(text="Submission count: None Total allowed: 20 Due date: None")]}
        )
        with temp_agent_config() as (cfg, _workdir):
            controller = VocareumController(mock.Mock(), None, cfg)
            with mock.patch.object(controller, "_candidate_frames", return_value=[frame]):
                self.assertIsNone(controller.is_lab_already_submitted())

    def test_picker_hides_labs_a_run_already_graded(self) -> None:
        """Canvas does not always mark an LTI item submitted, so our own history decides."""
        items = [
            {"title": "174-[JAWS]-Lab - Monitoring Infrastructure"},
            {"title": "175-[JAWS]-Lab - Networking"},
        ]
        todo, done = browser_manager_module.BrowserManager._split_already_graded(
            items, ["174-[JAWS]-Lab - Monitoring Infrastructure"]
        )
        self.assertEqual([i["title"] for i in todo], ["175-[JAWS]-Lab - Networking"])
        self.assertEqual([i["title"] for i in done], ["174-[JAWS]-Lab - Monitoring Infrastructure"])

    def test_graded_lab_titles_need_a_passing_submission(self) -> None:
        with temp_agent_config() as (_cfg, workdir):
            results = workdir / "results.json"
            results.write_text(
                json.dumps(
                    [
                        {"status": "submitted", "target": "174-Lab A", "submission": {"passed": True}},
                        {"status": "submitted", "target": "175-Lab B", "submission": {"passed": False}},
                        {"status": "failed", "target": "176-Lab C"},
                    ]
                ),
                encoding="utf-8",
            )
            titles = browser_manager_module.graded_lab_titles(results)
        self.assertEqual(titles, ["174-Lab A"])

    def test_submit_with_failures_is_opt_in(self) -> None:
        with mock.patch.object(sys, "argv", ["main.py"]):
            args = agent_main.parse_args()
        self.assertFalse(args.submit_with_failures)

    def test_failed_tasks_block_submission(self) -> None:
        results = [
            {"id": "1", "title": "Create bucket", "status": "passed", "details": ""},
            {"id": "2", "title": "Enable versioning", "status": "failed", "details": "verify=versioning disabled"},
        ]
        problems = agent_main.summarise_task_failures(results)
        self.assertEqual(len(problems), 1)
        self.assertIn("Enable versioning", problems[0])
        self.assertIn("versioning disabled", problems[0])
        self.assertEqual(agent_main.summarise_task_failures([{"status": "passed"}]), [])

    def test_skipped_tasks_also_block_submission(self) -> None:
        problems = agent_main.summarise_task_failures([{"id": "1", "title": "Static site", "status": "skipped"}])
        self.assertEqual(len(problems), 1)
        self.assertIn("skipped", problems[0])

    def test_step_narration_explains_why_and_how(self) -> None:
        said: list[str] = []
        narrator = mock.Mock()
        narrator.say.side_effect = lambda action, reason=None: said.append(Narrator.format_message(action, reason))
        with temp_agent_config() as (cfg, _workdir):
            solver = lab_solver_module.LabSolver(cfg, llm_client=mock.Mock(), narrator=narrator)
            task = lab_solver_module.LabTask(
                id="t1",
                title="Create the bucket",
                description="",
                rationale="the site needs somewhere to store objects",
                aws_cli_commands=["aws s3 mb s3://demo"],
                expected_condition="the bucket exists",
            )
            solver._narrate_step(task, 2, 3)
        speech = " ".join(said)
        self.assertIn("Step 2 of 3", speech)
        self.assertIn("the site needs somewhere to store objects", speech)
        self.assertIn("aws s3 mb s3://demo", speech)
        self.assertIn("the bucket exists", speech)

    def test_failed_step_is_narrated_as_not_submitted(self) -> None:
        said: list[str] = []
        narrator = mock.Mock()
        narrator.say.side_effect = lambda action, reason=None: said.append(Narrator.format_message(action, reason))
        with temp_agent_config() as (cfg, _workdir):
            solver = lab_solver_module.LabSolver(cfg, llm_client=mock.Mock(), narrator=narrator)
            task = lab_solver_module.LabTask(id="t1", title="Enable versioning", description="")
            solver._narrate_result(task, 2, 3, "failed", "verify=versioning disabled")
        speech = " ".join(said)
        self.assertIn("did not pass", speech)
        self.assertIn("will not be submitted", speech)

    def test_narration_is_not_dropped_while_a_sentence_plays(self) -> None:
        # One spoken sentence blocks the worker for seconds; an 8s lag dropped the next steps.
        self.assertGreaterEqual(Narrator(enabled=False).max_lag_sec, 20)

    def test_reset_session_deletes_the_saved_profile(self) -> None:
        with temp_agent_config() as (cfg, _workdir):
            profile = Path(cfg.browser_session_dir).resolve()
            profile.mkdir(parents=True, exist_ok=True)
            (profile / "Cookies").write_text("state", encoding="utf-8")
            logger = self._capture_logger(io.StringIO())
            agent_main.reset_browser_session(cfg, logger)
        self.assertFalse(profile.exists())

    def test_reset_session_refuses_to_delete_a_bare_root(self) -> None:
        logger = self._capture_logger(io.StringIO())
        agent_main.reset_browser_session(mock.Mock(browser_session_dir=Path("/")), logger)
        self.assertTrue(Path("/").exists())

    def test_stale_aws_cookies_are_expired_but_canvas_is_kept(self) -> None:
        """A previous lab's console session blocks the next account from signing in."""
        context = mock.Mock()
        context.cookies.return_value = [
            {"name": "_normandy_session", "value": "abc", "domain": ".instructure.com", "path": "/"},
            {"name": "aws-creds", "value": "x", "domain": ".aws.amazon.com", "path": "/"},
            {"name": "aws-userInfo", "value": "y", "domain": "signin.aws.amazon.com", "path": "/"},
            {"name": "session", "value": "z", "domain": ".amazonaws.com", "path": "/"},
        ]
        with temp_agent_config() as (cfg, _workdir):
            controller = VocareumController(mock.Mock(), context, cfg)
            controller._clear_aws_cookies()
        written = context.add_cookies.call_args[0][0]
        self.assertEqual({c["name"] for c in written}, {"aws-creds", "aws-userInfo", "session"})
        self.assertTrue(all(c["expires"] == 0 for c in written))

    def test_aws_account_switch_block_is_detected(self) -> None:
        page = mock.Mock()
        page.locator.return_value.inner_text.return_value = (
            "Amazon Web Services Sign In You must first log out before logging into a different AWS account."
        )
        self.assertTrue(VocareumController.aws_account_switch_blocked(page))
        page.locator.return_value.inner_text.return_value = "AWS Management Console"
        self.assertFalse(VocareumController.aws_account_switch_blocked(page))

    def test_ui_settle_pauses_before_acting(self) -> None:
        page = mock.Mock()
        with temp_agent_config() as (cfg, _workdir):
            controller = VocareumController(page, None, cfg)
            controller.wait_for_ui_to_settle(2.0)
        page.wait_for_timeout.assert_called_once_with(2000)

    def test_end_lab_clicks_the_toolbar_button_and_confirms(self) -> None:
        """Submitting leaves the sandbox running, so the session has to be ended explicitly."""
        frame = FakeFrameBySelector({})
        with temp_agent_config() as (cfg, _workdir):
            controller = VocareumController(mock.Mock(), None, cfg)
            with mock.patch.object(controller, "_candidate_frames", return_value=[frame]), mock.patch.object(
                controller, "_find_visible_control", return_value=FakeItem(text="End Lab")
            ) as finder, mock.patch.object(controller, "_click_resilient") as clicker, mock.patch.object(
                controller, "_confirm_end_lab"
            ) as confirmer:
                self.assertTrue(controller.end_lab())
        self.assertTrue(finder.called)
        clicker.assert_called_once()
        confirmer.assert_called_once()

    def test_end_lab_is_a_no_op_when_the_button_is_absent(self) -> None:
        frame = FakeFrameBySelector({})
        frame.url = "https://labs.vocareum.com/main/main.php?m=clabide"
        with temp_agent_config() as (cfg, _workdir):
            controller = VocareumController(mock.Mock(), None, cfg)
            with mock.patch.object(controller, "_candidate_frames", return_value=[frame]), mock.patch.object(
                controller, "_find_visible_control", return_value=None
            ), mock.patch.object(controller, "_shadow_dom_click_by_label", return_value=False), mock.patch.object(
                controller, "_click_resilient"
            ) as clicker:
                self.assertFalse(controller.end_lab())
        clicker.assert_not_called()

    def test_visible_credentials_are_used_without_clicking(self) -> None:
        """A panel a human already opened must be read, not re-clicked shut."""
        block = (
            "AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE "
            "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY "
            "AWS_DEFAULT_REGION=us-west-2"
        )
        frame = FakeFrameBySelector({"body": [FakeItem(text=block)]})
        with temp_agent_config() as (cfg, _workdir):
            controller = VocareumController(mock.Mock(), None, cfg)
            with mock.patch.object(controller, "_candidate_frames", return_value=[frame]):
                creds = controller._read_visible_credentials()
        self.assertIsNotNone(creds)
        self.assertEqual(creds.access_key_id, "AKIAIOSFODNN7EXAMPLE")
        self.assertEqual(creds.region, "us-west-2")

    def test_credentials_are_read_from_a_textarea_value(self) -> None:
        """A credentials panel in a textarea must not look empty: inner_text() returns ''."""
        block = (
            "AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE\n"
            "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY\n"
            "AWS_DEFAULT_REGION=us-west-2"
        )
        frame = FakeFrameBySelector({"textarea": [FakeItem(value=block)]})
        with temp_agent_config() as (cfg, _workdir):
            controller = VocareumController(mock.Mock(), None, cfg)
            text = controller._credential_text_from_frame(frame)
            creds = parse_aws_credentials(text, default_region="us-east-1")
        self.assertEqual(creds.access_key_id, "AKIAIOSFODNN7EXAMPLE")
        self.assertEqual(creds.region, "us-west-2")

    def test_credentials_are_read_from_a_hidden_free_body(self) -> None:
        """Body text remains a valid source when no dedicated container exists."""
        block = (
            "AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE "
            "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
        )
        frame = FakeFrameBySelector({"body": [FakeItem(text=block)]})
        with temp_agent_config() as (cfg, _workdir):
            controller = VocareumController(mock.Mock(), None, cfg)
            text = controller._credential_text_from_frame(frame)
        self.assertIn("AWS_ACCESS_KEY_ID", text)

    def test_credentials_are_recovered_from_raw_html_when_controls_fail(self) -> None:
        """If Details never opens, the keys may still be in the rendered HTML."""
        html = (
            "<html><body><div class='vocbtn2'>Details</div>"
            "<pre>AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE\n"
            "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY\n"
            "AWS_DEFAULT_REGION=eu-west-1</pre></body></html>"
        )

        class HtmlFrame:
            def content(self) -> str:
                return html

        with temp_agent_config() as (cfg, _workdir):
            controller = VocareumController(mock.Mock(), None, cfg)
            with mock.patch.object(controller, "_candidate_frames", return_value=[HtmlFrame()]):
                creds = controller._credentials_from_raw_html()
        self.assertIsNotNone(creds)
        self.assertEqual(creds.access_key_id, "AKIAIOSFODNN7EXAMPLE")
        self.assertEqual(creds.region, "eu-west-1")

    def test_raw_html_scan_returns_none_when_no_keys_are_present(self) -> None:
        class EmptyFrame:
            def content(self) -> str:
                return "<html><body>nothing here</body></html>"

        with temp_agent_config() as (cfg, _workdir):
            controller = VocareumController(mock.Mock(), None, cfg)
            with mock.patch.object(controller, "_candidate_frames", return_value=[EmptyFrame()]):
                self.assertIsNone(controller._credentials_from_raw_html())

    def test_submit_confirmation_without_a_terminal_does_not_crash(self) -> None:
        """--confirm-submit must not hit EOFError after the lab work is already done."""
        page = mock.Mock()
        page.is_closed.return_value = False
        page.frames = []
        page.url = "https://labs.vocareum.com/main/main.php"
        with temp_agent_config() as (cfg, _workdir):
            controller = VocareumController(page, None, cfg)
            with mock.patch.object(
                browser_manager_module, "_stdin_is_interactive", return_value=False
            ), mock.patch("builtins.input", side_effect=AssertionError("must not prompt")):
                with self.assertRaises(RuntimeError) as ctx:
                    controller.submit_lab(confirm_submit=True)
        # Reaching the real submit lookup (no frames in this double) proves stdin was never touched.
        self.assertIn("Submit", str(ctx.exception))

    def test_missing_aws_cli_is_reported_before_tasks_run(self) -> None:
        stream = io.StringIO()
        logger = self._capture_logger(stream)
        with temp_agent_config() as (_cfg, _workdir):
            fake_llm = mock.Mock()
            fake_browser = mock.Mock()
            fake_browser.return_value.start.side_effect = RuntimeError("Missing X server or $DISPLAY")
            argv = ["run_lab.py", "--labs", "186-[JAWS]-Lab - Monitoring Infrastructure"]
            with mock.patch.object(sys, "argv", argv), mock.patch.object(
                agent_main, "setup_logging", lambda _logs_dir: logger
            ), mock.patch.object(agent_main, "LLMClient", fake_llm), mock.patch.object(
                agent_main, "BrowserManager", fake_browser
            ), mock.patch.object(agent_main.shutil, "which", return_value=None):
                run_lab_launcher.main()
        output = stream.getvalue()
        self.assertIn("AWS CLI", output)
        self.assertIn("brew install awscli", output)

    def test_main_reports_browser_launch_failure_cleanly(self) -> None:
        stream = io.StringIO()
        logger = self._capture_logger(stream)
        with temp_agent_config() as (_cfg, workdir):
            fake_llm = mock.Mock()
            fake_browser = mock.Mock()
            fake_browser.return_value.start.side_effect = RuntimeError("Missing X server or $DISPLAY")
            argv = ["run_lab.py", "--labs", "186-[JAWS]-Lab - Monitoring Infrastructure"]
            with mock.patch.object(sys, "argv", argv), mock.patch.object(
                agent_main, "setup_logging", lambda _logs_dir: logger
            ), mock.patch.object(agent_main, "LLMClient", fake_llm), mock.patch.object(
                agent_main, "BrowserManager", fake_browser
            ):
                exit_code = run_lab_launcher.main()

            output = stream.getvalue()
            self.assertEqual(exit_code, 3)
            self.assertIn("Could not launch the browser", output)
            self.assertIn("Missing X server", output)
            self.assertIn("No lab was opened", output)
            self.assertNotIn("Traceback", output)
            self.assertFalse((workdir / "results.json").exists())

    def test_run_lab_rejects_an_empty_selector_cleanly(self) -> None:
        stderr = io.StringIO()
        with mock.patch.object(sys, "argv", ["run_lab.py", "--labs", " , "]), contextlib.redirect_stderr(stderr):
            exit_code = run_lab_launcher.main()
        self.assertEqual(exit_code, 2)
        self.assertIn("No lab identifiers given", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_run_lab_reports_a_missing_sibling_module_cleanly(self) -> None:
        """A partial copy of the folder must explain itself, not raise ModuleNotFoundError."""
        stderr = io.StringIO()
        missing = ModuleNotFoundError("No module named 'narrator'")
        with mock.patch.object(run_lab_launcher, "_main", None), mock.patch.object(
            run_lab_launcher, "_MAIN_IMPORT_ERROR", missing
        ), mock.patch.object(sys, "argv", ["run_lab.py"]), contextlib.redirect_stderr(stderr):
            exit_code = run_lab_launcher.main()
        output = stderr.getvalue()
        self.assertEqual(exit_code, 2)
        self.assertIn("narrator", output)
        self.assertIn("sibling modules", output)
        self.assertIn("git pull", output)
        self.assertNotIn("Traceback", output)

    def test_run_lab_without_labs_reaches_the_numbered_picker(self) -> None:
        """Omitting --labs must fall through to main.py's numbered list, not exit 2."""
        saved = {k: os.environ.get(k) for k in ("HEADLESS", "VOICE_ENABLED")}
        stderr = io.StringIO()
        try:
            with mock.patch.object(sys, "argv", ["run_lab.py"]), contextlib.redirect_stderr(stderr), mock.patch.object(
                run_lab_launcher, "_main", return_value=0
            ) as delegated:
                exit_code = run_lab_launcher.main()
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.assertEqual(exit_code, 0)
        delegated.assert_called_once()
        self.assertNotIn("No lab identifiers given", stderr.getvalue())
        self.assertNotIn("--labs", sys.argv)

    def test_numbered_picker_maps_numbers_to_lab_titles(self) -> None:
        with temp_agent_config() as (cfg, _workdir):
            manager = browser_manager_module.BrowserManager(cfg)
            listed = [
                {"domIdx": 1, "title": "186-[JAWS]-Lab - Monitoring Infrastructure", "href": "a"},
                {"domIdx": 2, "title": "187-[JAWS]-Lab - Cost Explorer", "href": "b"},
            ]
            with mock.patch.object(manager, "ensure_canvas_authenticated", return_value=mock.Mock()), mock.patch.object(
                manager, "list_unsubmitted_labs", return_value=listed
            ), mock.patch.object(browser_manager_module, "_stdin_is_interactive", return_value=True), mock.patch(
                "builtins.input", return_value="2, 187-[JAWS]-Lab - Cost Explorer"
            ):
                chosen = manager.prompt_unsubmitted_labs()
        self.assertEqual(
            chosen,
            ["187-[JAWS]-Lab - Cost Explorer", "187-[JAWS]-Lab - Cost Explorer"],
        )

    def test_numbered_picker_rejects_an_out_of_range_number(self) -> None:
        with temp_agent_config() as (cfg, _workdir):
            manager = browser_manager_module.BrowserManager(cfg)
            listed = [{"domIdx": 1, "title": "186-[JAWS]-Lab - Monitoring Infrastructure", "href": "a"}]
            with mock.patch.object(manager, "ensure_canvas_authenticated", return_value=mock.Mock()), mock.patch.object(
                manager, "list_unsubmitted_labs", return_value=listed
            ), mock.patch.object(browser_manager_module, "_stdin_is_interactive", return_value=True), mock.patch(
                "builtins.input", return_value="9"
            ):
                with self.assertRaises(ValueError) as ctx:
                    manager.prompt_unsubmitted_labs()
        self.assertIn("Invalid selection number", str(ctx.exception))

    def test_narrator_graceful_fallback_when_audio_errors(self) -> None:
        def broken_speaker(_: str) -> None:
            raise OSError("No audio device available")

        with Narrator(enabled=True, speak_fn=broken_speaker) as narrator:
            narrator.say("Testing audio resilience", "Errors in TTS must never crash the agent")
            narrator.flush(timeout=1.0)


if __name__ == "__main__":
    unittest.main()

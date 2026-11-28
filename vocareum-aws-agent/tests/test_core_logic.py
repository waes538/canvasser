from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from config import AgentConfig  # noqa: E402
from narrator import Narrator  # noqa: E402
from vocareum_controller import html_to_clean_markdown, parse_aws_credentials, parse_grade_output  # noqa: E402
from lab_solver import extract_json_payload, parse_execution_plan, retry_on_transient  # noqa: E402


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
                self.assertEqual(cfg.llm_provider, "gemini")
                self.assertEqual(cfg.llm_model, "gemini-2.5-flash")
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

    def test_narrator_graceful_fallback_when_audio_errors(self) -> None:
        def broken_speaker(_: str) -> None:
            raise OSError("No audio device available")

        with Narrator(enabled=True, speak_fn=broken_speaker) as narrator:
            narrator.say("Testing audio resilience", "Errors in TTS must never crash the agent")
            narrator.flush(timeout=1.0)


if __name__ == "__main__":
    unittest.main()

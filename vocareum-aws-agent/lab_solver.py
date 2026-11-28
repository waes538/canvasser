from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Literal, Optional, TypeVar

import boto3
from botocore.exceptions import ClientError, EndpointConnectionError
from playwright.sync_api import Page
from pydantic import BaseModel, Field

from config import AgentConfig
from narrator import Narrator
from vocareum_controller import AWSCredentials

logger = logging.getLogger("vocareum_agent.solver")

F = TypeVar("F", bound=Callable[..., Any])

TRANSIENT_BOTO_CODES = {
    "Throttling",
    "ThrottlingException",
    "RequestLimitExceeded",
    "TooManyRequestsException",
    "ServiceUnavailable",
    "InternalError",
    "RequestTimeout",
}


class Boto3Call(BaseModel):
    service: str
    method: str
    kwargs: dict[str, Any] = Field(default_factory=dict)


class LabTask(BaseModel):
    id: str
    title: str
    description: str
    rationale: str = ""
    execution_mode: Literal["aws_cli", "boto3", "console_ui"] = "aws_cli"
    aws_cli_commands: list[str] = Field(default_factory=list)
    boto3_calls: list[Boto3Call] = Field(default_factory=list)
    verification_command: str = ""
    expected_condition: str = ""
    ui_fallback_steps: list[str] = Field(default_factory=list)


class ExecutionPlan(BaseModel):
    lab_title: str
    summary: str
    aws_region: str = "us-east-1"
    tasks: list[LabTask]


def retry_on_transient(
    max_attempts: int = 4,
    initial_delay: float = 2.0,
    backoff: float = 2.0,
) -> Callable[[F], F]:
    def decorator(func: F) -> F:
        @wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            delay = initial_delay
            last_exc: Optional[Exception] = None
            for attempt in range(1, max_attempts + 1):
                try:
                    return func(*args, **kwargs)
                except ClientError as exc:
                    code = exc.response.get("Error", {}).get("Code", "")
                    if code not in TRANSIENT_BOTO_CODES or attempt == max_attempts:
                        raise
                    last_exc = exc
                except (EndpointConnectionError, TimeoutError, ConnectionError) as exc:
                    if attempt == max_attempts:
                        raise
                    last_exc = exc
                except subprocess.CalledProcessError as exc:
                    stderr = (exc.stderr or "").lower()
                    transient = any(
                        token in stderr
                        for token in ("throttl", "rate exceeded", "timed out", "temporarily unavailable", "connection reset")
                    )
                    if not transient or attempt == max_attempts:
                        raise
                    last_exc = exc
                logger.warning("Transient error on %s (attempt %d/%d): %s. Retrying in %.1fs...", func.__name__, attempt, max_attempts, last_exc, delay)
                time.sleep(delay)
                delay *= backoff
            raise last_exc
        return wrapper  # type: ignore[return-value]
    return decorator


def extract_json_payload(raw_text: str) -> dict[str, Any]:
    text = raw_text.strip()
    fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL | re.IGNORECASE)
    if fence_match:
        text = fence_match.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            text = text[start : end + 1]
    return json.loads(text)


def parse_execution_plan(raw_text: str) -> ExecutionPlan:
    return ExecutionPlan.model_validate(extract_json_payload(raw_text))


class LLMClient:
    def __init__(self, config: AgentConfig) -> None:
        self.config = config

    def generate_json(self, system_prompt: str, user_prompt: str, json_schema: Optional[dict[str, Any]] = None) -> str:
        provider = self.config.llm_provider
        if provider == "gemini":
            from google import genai
            from google.genai import types
            client = genai.Client(api_key=self.config.gemini_api_key)
            resp = client.models.generate_content(
                model=self.config.llm_model,
                contents=user_prompt,
                config=types.GenerateContentConfig(system_instruction=system_prompt, response_mime_type="application/json", temperature=0.1),
            )
            return resp.text or ""
        if provider == "openai":
            from openai import OpenAI
            client = OpenAI(api_key=self.config.openai_api_key)
            resp = client.chat.completions.create(
                model=self.config.llm_model,
                response_format={"type": "json_object"},
                temperature=0.1,
                messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
            )
            return resp.choices[0].message.content or ""
        if provider == "anthropic":
            import anthropic
            client = anthropic.Anthropic(api_key=self.config.anthropic_api_key)
            resp = client.messages.create(
                model=self.config.llm_model,
                max_tokens=4096,
                temperature=0.1,
                system=system_prompt,
                messages=[{"role": "user", "content": user_prompt}],
            )
            return "".join(block.text for block in resp.content if hasattr(block, "text"))
        if provider == "ollama":
            import httpx
            resp = httpx.post(
                f"{self.config.ollama_base_url.rstrip('/')}/api/chat",
                json={
                    "model": self.config.llm_model,
                    "format": (json_schema if json_schema is not None else "json"),
                    "stream": False,
                    "keep_alive": "15m",
                    "options": {"num_ctx": 12288, "num_predict": 2048, "temperature": 0.1},
                    "messages": [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
                },
                timeout=300.0,
            )
            resp.raise_for_status()
            return resp.json()["message"]["content"]
        raise ValueError(f"Unsupported LLM_PROVIDER: {provider}")


PLANNER_SYSTEM_PROMPT = """You are a Principal AWS Cloud & Automation Engineer.
Convert the provided AWS lab instructions (Markdown) into a deterministic, ordered JSON execution plan.
Rules:
1. Return ONLY valid JSON matching the ExecutionPlan schema (`lab_title`, `summary`, `aws_region`, `tasks`).
2. Keep `description` and `rationale` concise (1 short sentence each).
3. Strongly prefer `execution_mode`: `"aws_cli"` over `"boto3"` with non-interactive flags (`--output json`).
4. Include exact resource names, tags, CIDR blocks, security group rules, IAM roles, or instance/DB parameters from the lab guide.
5. NEVER output placeholder IDs or tokens like `i-nnnnnnnnnn`, `vpc-xxxxxxxx`, or `<public-ip>`. Resolve dynamic IDs inline using bash subcommands, e.g. `INSTANCE_ID=$(aws ec2 describe-instances --filters "Name=instance-state-name,Values=running" --query "Reservations[0].Instances[0].InstanceId" --output text)`.
6. When resizing an EC2 instance, ALWAYS run: `aws ec2 stop-instances` -> `aws ec2 wait instance-stopped` -> `aws ec2 modify-instance-attribute --instance-type "{\\"Value\\": \\"t3.micro\\"}"` -> `aws ec2 start-instances` -> `aws ec2 wait instance-running`.
7. Never emit interactive `ssh` commands (use `aws ssm send-command` when remote OS commands are needed) and omit manual pen-and-paper cost worksheet questions that do not create or modify AWS resources."""


class LabSolver:
    def __init__(self, config: AgentConfig, llm_client: Optional[LLMClient] = None, narrator: Optional[Narrator] = None) -> None:
        self.config = config
        self.llm = llm_client or LLMClient(config)
        self.narrator = narrator or Narrator(enabled=False)

    def plan_tasks(self, instructions_md: str, region: str) -> ExecutionPlan:
        clean_md = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\u200b-\u200f\ufeff]", "", instructions_md)[:9500]
        logger.info("Generating AWS execution plan via %s (%s, %d chars)...", self.config.llm_provider, self.config.llm_model, len(clean_md))
        self.narrator.say("Planning AWS tasks", f"Using {self.config.llm_model} to convert the Markdown guide into ordered CLI steps.")
        raw_json = self.llm.generate_json(
            PLANNER_SYSTEM_PROMPT,
            f"Target AWS Region: {region}\n\nLab Instructions (Markdown):\n---\n{clean_md}\n---",
            json_schema=ExecutionPlan.model_json_schema(),
        )
        plan = parse_execution_plan(raw_json)
        logger.info("Planned %d tasks for lab '%s'.", len(plan.tasks), plan.lab_title)
        self.narrator.say(f"Planned {len(plan.tasks)} tasks for {plan.lab_title}", plan.summary)
        return plan

    @staticmethod
    def format_dry_run_plan(plan: ExecutionPlan) -> str:
        lines = [f"=== DRY RUN PLAN: {plan.lab_title} (region: {plan.aws_region}) ===", f"Summary: {plan.summary}", ""]
        for idx, task in enumerate(plan.tasks, start=1):
            lines.append(f"[{idx}] {task.id}: {task.title} (mode={task.execution_mode})")
            lines.append(f"    Description: {task.description}")
            for cmd in task.aws_cli_commands:
                lines.append(f"    CLI: {cmd}")
            for call in task.boto3_calls:
                lines.append(f"    Boto3: {call.service}.{call.method}({json.dumps(call.kwargs)})")
            if task.verification_command:
                lines.append(f"    Verify: {task.verification_command}")
            lines.append("")
        return "\n".join(lines)

    @retry_on_transient(max_attempts=4, initial_delay=2.0, backoff=2.0)
    def _run_aws_cli(self, command: str, env: dict[str, str]) -> str:
        logger.info("Executing AWS CLI: %s", command)
        res = subprocess.run(command, shell=True, env=env, capture_output=True, text=True, check=True, timeout=300)
        return (res.stdout or "").strip()

    @retry_on_transient(max_attempts=4, initial_delay=2.0, backoff=2.0)
    def _run_boto3_call(self, call: Boto3Call, session: boto3.Session) -> Any:
        logger.info("Executing boto3: %s.%s(%s)", call.service, call.method, call.kwargs)
        return getattr(session.client(call.service), call.method)(**call.kwargs)

    def _verify_task(self, task: LabTask, env: dict[str, str]) -> tuple[bool, str]:
        if not task.verification_command:
            return True, "No verification command specified."
        last_output = ""
        for attempt in range(1, 5):
            try:
                out = self._run_aws_cli(task.verification_command, env)
                last_output = out
                if out and out not in {"[]", "{}", "null"}:
                    return True, out[:500]
            except Exception as exc:
                last_output = str(exc)
            time.sleep(5)
        return False, last_output[:500]

    def _execute_console_ui_fallback(self, aws_page: Optional[Page], task: LabTask) -> tuple[bool, str]:
        if aws_page is None or aws_page.is_closed():
            return False, "AWS Console Playwright page is not available for UI fallback."
        aws_page.bring_to_front()
        aws_page.wait_for_load_state("domcontentloaded")
        for step_num in range(1, 12):
            controls = aws_page.evaluate(
                """() => Array.from(document.querySelectorAll('button, a, input, select, [role='button']'))
                .filter(el => el.offsetParent !== null)
                .slice(0, 60)
                .map(el => ({
                    tag: el.tagName.toLowerCase(),
                    text: (el.innerText || el.value || el.getAttribute('aria-label') || '').trim().slice(0, 80),
                    id: el.id || ''
                }))"""
            )
            raw = self.llm.generate_json(
                "You drive Playwright inside AWS Console. Output JSON: {\"action\": \"click\"|\"fill\"|\"goto\"|\"done\"|\"fail\", \"selector\": \"...\", \"value\": \"...\", \"reason\": \"...\"}.",
                json.dumps({"task": task.model_dump(), "url": aws_page.url, "step": step_num, "controls": controls}),
            )
            act = extract_json_payload(raw)
            if act.get("action") == "done":
                return True, act.get("reason", "UI fallback completed.")
            if act.get("action") == "fail":
                return False, act.get("reason", "UI fallback failed.")
            try:
                if act.get("action") == "goto" and act.get("value"):
                    aws_page.goto(act["value"], wait_until="domcontentloaded")
                elif act.get("action") == "click" and act.get("selector"):
                    aws_page.locator(act["selector"]).first.click(timeout=10000)
                elif act.get("action") == "fill" and act.get("selector"):
                    aws_page.locator(act["selector"]).first.fill(str(act.get("value", "")), timeout=10000)
                aws_page.wait_for_timeout(1500)
            except Exception as exc:
                logger.warning("UI fallback step %d error: %s", step_num, exc)
        return False, "Exceeded max UI fallback steps."

    @staticmethod
    def _load_checkpoints(checkpoint_file: Optional[Path], lab_key: str) -> set[str]:
        if checkpoint_file is None or not checkpoint_file.exists():
            return set()
        try:
            return set(json.loads(checkpoint_file.read_text(encoding="utf-8")).get(lab_key, []))
        except Exception:
            return set()

    @staticmethod
    def _save_checkpoint(checkpoint_file: Optional[Path], lab_key: str, task_id: str) -> None:
        if checkpoint_file is None:
            return
        data: dict[str, list[str]] = {}
        if checkpoint_file.exists():
            try:
                data = json.loads(checkpoint_file.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        completed = set(data.get(lab_key, []))
        completed.add(task_id)
        data[lab_key] = sorted(completed)
        checkpoint_file.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def execute_plan(
        self,
        plan: ExecutionPlan,
        creds: Optional[AWSCredentials],
        aws_console_page: Optional[Page] = None,
        checkpoint_file: Optional[Path] = None,
        lab_key: str = "",
    ) -> list[dict[str, Any]]:
        if creds is None:
            return [{"id": t.id, "title": t.title, "rationale": t.rationale, "status": "skipped", "details": "No AWS sandbox credentials."} for t in plan.tasks]
        completed_ids = self._load_checkpoints(checkpoint_file, lab_key or plan.lab_title)
        env = os.environ.copy()
        env.update(creds.to_env_dict())
        session = boto3.Session(
            aws_access_key_id=creds.access_key_id,
            aws_secret_access_key=creds.secret_access_key,
            aws_session_token=creds.session_token,
            region_name=creds.region,
        )
        results: list[dict[str, Any]] = []
        for task in plan.tasks:
            if task.id in completed_ids:
                logger.info("--- Skipping already-passed task %s (checkpoint) ---", task.id)
                results.append({"id": task.id, "title": task.title, "rationale": task.rationale, "status": "passed", "details": "Resumed from checkpoint."})
                continue
            logger.info("--- Starting task %s: %s ---", task.id, task.title)
            self.narrator.say(f"Running {task.title}", task.rationale or task.description)
            status, details = "pending", ""
            try:
                if task.execution_mode == "console_ui":
                    ok, details = self._execute_console_ui_fallback(aws_console_page, task)
                    status = "passed" if ok else "failed"
                else:
                    outputs = [self._run_aws_cli(cmd, env) for cmd in task.aws_cli_commands]
                    for call in task.boto3_calls:
                        outputs.append(json.dumps(self._run_boto3_call(call, session), default=str)[:500])
                    verified, verify_out = self._verify_task(task, env)
                    if verified:
                        status, details = "passed", (verify_out or "\n".join(outputs)[:500])
                    else:
                        ok, fb = self._execute_console_ui_fallback(aws_console_page, task)
                        status = "passed" if ok else "failed"
                        details = f"verify={verify_out}; ui_fallback={fb}"
            except Exception as exc:
                logger.error("Task %s failed: %s", task.id, exc)
                ok, fb = self._execute_console_ui_fallback(aws_console_page, task)
                status = "passed" if ok else "failed"
                details = f"api_error={exc}; ui_fallback={fb}"
            if status == "passed":
                self._save_checkpoint(checkpoint_file, lab_key or plan.lab_title, task.id)
            results.append({"id": task.id, "title": task.title, "rationale": task.rationale, "status": status, "details": details})
            logger.info("Task %s finished with status=%s", task.id, status)
        return results

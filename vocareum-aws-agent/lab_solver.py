from __future__ import annotations

import hashlib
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


class LLMConfigurationError(RuntimeError):
    """Raised when the configured LLM provider cannot be used (missing or invalid credentials)."""


# provider -> (config attribute, human readable description of the credential)
PROVIDER_CREDENTIALS: dict[str, tuple[str, str]] = {
    "gemini": ("gemini_api_key", "a Gemini API key from https://aistudio.google.com/apikey (it starts with 'AIza')"),
    "openai": ("openai_api_key", "an OpenAI API key (it starts with 'sk-')"),
    "anthropic": ("anthropic_api_key", "an Anthropic API key (it starts with 'sk-ant-')"),
}

# OAuth access tokens and JWTs are not API keys; providers reject them as unauthenticated.
NON_API_KEY_PREFIXES = ("ya29.", "eyJ")

# Substrings that identify an authentication/authorization rejection rather than a transient fault.
AUTH_ERROR_MARKERS = (
    "401",
    "403",
    "unauthenticated",
    "permission_denied",
    "api key not valid",
    "api_key_invalid",
    "access_token_type_unsupported",
    "invalid api key",
    "incorrect api key",
    "authenticationerror",
)


def credential_env_var(provider: str) -> Optional[str]:
    spec = PROVIDER_CREDENTIALS.get(provider)
    return spec[0].upper() if spec else None


def validate_llm_credentials(config: AgentConfig) -> None:
    """Fails fast with an actionable message when the provider credential is missing or is not an API key."""
    spec = PROVIDER_CREDENTIALS.get(config.llm_provider)
    if spec is None:
        return
    attr, human = spec
    env_var = attr.upper()
    key = str(getattr(config, attr, "") or "").strip()
    if not key:
        raise LLMConfigurationError(
            f"{env_var} is empty, so LLM_PROVIDER={config.llm_provider} cannot plan any tasks. "
            f"Add {human} to vocareum-aws-agent/.env, or set LLM_PROVIDER=ollama to plan with a local model."
        )
    if key.startswith(NON_API_KEY_PREFIXES):
        raise LLMConfigurationError(
            f"{env_var} looks like an OAuth access token, not an API key. {config.llm_provider} rejects it with "
            f"'API key not valid' (ACCESS_TOKEN_TYPE_UNSUPPORTED). Replace it with {human}."
        )


def describe_llm_auth_error(exc: Exception, config: AgentConfig) -> Optional[str]:
    """Returns an actionable message when the provider rejected our credentials, else None."""
    text = f"{exc}".lower()
    if not any(marker in text for marker in AUTH_ERROR_MARKERS):
        return None
    spec = PROVIDER_CREDENTIALS.get(config.llm_provider)
    env_var = spec[0].upper() if spec else "the API key"
    human = spec[1] if spec else "a valid API key"
    return (
        f"{config.llm_provider} rejected {env_var} while planning with model {config.llm_model}. "
        f"Refresh it with {human} and re-run; nothing was changed in the AWS lab. Provider said: {exc}"
    )


def check_provider_reachable(config: AgentConfig, timeout: float = 5.0) -> None:
    """Fails fast when a keyless local provider is not answering, before a lab is opened."""
    if config.llm_provider != "ollama":
        return
    import httpx

    base = config.ollama_base_url.rstrip("/")
    try:
        response = httpx.get(f"{base}/api/version", timeout=timeout)
        response.raise_for_status()
    except Exception as exc:
        raise LLMConfigurationError(
            f"OLLAMA_BASE_URL={base} is not answering, so LLM_PROVIDER=ollama cannot plan any tasks. "
            f"Start the daemon with 'ollama serve' and pull {config.llm_model}, "
            f"or switch to LLM_PROVIDER=gemini with a GEMINI_API_KEY. ({exc})"
        ) from exc


# Cheap read-only endpoint per provider that answers 200 only for a key the provider accepts.
PROVIDER_AUTH_PROBES: dict[str, tuple[str, dict[str, str]]] = {
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/models", {}),
    "openai": ("https://api.openai.com/v1/models", {}),
    "anthropic": ("https://api.anthropic.com/v1/models", {"anthropic-version": "2023-06-01"}),
}


def check_provider_auth(config: AgentConfig, timeout: float = 10.0) -> None:
    """Confirms the provider accepts the key before a sandbox is opened and billed.

    Only a definitive rejection (HTTP 400/401/403) fails here. A network error or rate limit
    is logged and allowed through, so a flaky moment cannot block a working credential.
    """
    provider = config.llm_provider
    probe = PROVIDER_AUTH_PROBES.get(provider)
    if probe is None:
        return
    import httpx

    url, extra_headers = probe
    attr, human = PROVIDER_CREDENTIALS[provider]
    key = str(getattr(config, attr, "") or "").strip()
    headers = dict(extra_headers)
    params: dict[str, str] = {}
    if provider == "gemini":
        params["key"] = key
    elif provider == "openai":
        headers["Authorization"] = f"Bearer {key}"
    elif provider == "anthropic":
        headers["x-api-key"] = key

    try:
        response = httpx.get(url, headers=headers, params=params, timeout=timeout)
    except Exception as exc:
        logger.warning("Could not verify %s credentials (%s); planning will report it.", provider, exc)
        return

    if response.status_code in (400, 401, 403):
        # Providers wrap the one useful sentence in a wall of JSON; report just that sentence.
        detail = " ".join((response.text or "").split())
        try:
            parsed = json.loads(response.text or "{}")
            message = parsed.get("error", {}).get("message") if isinstance(parsed, dict) else None
            if message:
                detail = " ".join(str(message).split())
        except Exception:
            pass
        detail = detail[:160]
        raise LLMConfigurationError(
            f"{attr.upper()} was rejected by {provider} (HTTP {response.status_code}: {detail}). "
            f"Refresh it with {human} and re-run; no lab was opened."
        )


class LLMClient:
    def __init__(self, config: AgentConfig) -> None:
        self.config = config

    def check_credentials(self) -> None:
        """Raises LLMConfigurationError before a lab is opened if planning cannot authenticate or connect."""
        validate_llm_credentials(self.config)
        check_provider_reachable(self.config)
        check_provider_auth(self.config)

    def generate_json(self, system_prompt: str, user_prompt: str, json_schema: Optional[dict[str, Any]] = None) -> str:
        validate_llm_credentials(self.config)
        try:
            return self._generate_json(system_prompt, user_prompt, json_schema)
        except LLMConfigurationError:
            raise
        except Exception as exc:
            detail = describe_llm_auth_error(exc, self.config)
            if detail:
                raise LLMConfigurationError(detail) from exc
            raise

    def _generate_json(self, system_prompt: str, user_prompt: str, json_schema: Optional[dict[str, Any]] = None) -> str:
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

            url = f"{self.config.ollama_base_url.rstrip('/')}/api/chat"
            payload: dict[str, Any] = {
                "model": self.config.llm_model,
                "format": (json_schema if json_schema is not None else "json"),
                "stream": False,
                "keep_alive": "15m",
                # A full-lab plan runs well past 2048 tokens; truncating it yields invalid JSON,
                # which is the most common way a local model "errors out" mid-lab.
                "options": {"num_ctx": 12288, "num_predict": 4096, "temperature": 0.1},
                "messages": [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
            }
            resp = httpx.post(url, json=payload, timeout=300.0)
            if resp.status_code == 400 and json_schema is not None:
                # Ollama before 0.5 rejects a JSON-schema `format` with a bare 400. Plain JSON mode
                # plus the schema in the prompt still constrains the model enough to plan.
                logger.warning(
                    "Ollama rejected the JSON-schema format (HTTP 400); retrying in plain JSON mode. "
                    "Upgrade Ollama to 0.5+ for schema-constrained output."
                )
                payload["format"] = "json"
                payload["messages"] = list(payload["messages"]) + [
                    {"role": "user", "content": "Reply with JSON only."}
                ]
                resp = httpx.post(url, json=payload, timeout=300.0)
            if resp.status_code == 404:
                # Ollama answers 404 for an unknown model: a setup mistake, not a lab failure.
                raise LLMConfigurationError(
                    f"Ollama at {self.config.ollama_base_url} does not have the model "
                    f"{self.config.llm_model!r}. Pull it with 'ollama pull {self.config.llm_model}', "
                    "or set LLM_MODEL to a name printed by 'ollama list'."
                )
            resp.raise_for_status()
            return resp.json()["message"]["content"]
        raise ValueError(f"Unsupported LLM_PROVIDER: {provider}")


def resolve_lab_region(instructions_md: str, fallback: str, logger: logging.Logger) -> str:
    """Uses the region the lab instructions name when they name exactly one.

    Temporary credentials often have no region in the Details text, so every command would run
    against aws_default_region while the rubric inspects the region the lab actually names.
    """
    found = re.findall(r"\b([a-z]{2}-[a-z]+-\d)\b", instructions_md or "")
    unique = sorted(set(found))
    if len(unique) == 1 and unique[0] != fallback:
        logger.warning(
            "Lab instructions specify region %s but the session reports %s; using %s.",
            unique[0],
            fallback,
            unique[0],
        )
        return unique[0]
    if len(unique) > 1:
        logger.info("Lab instructions mention several regions (%s); keeping %s.", ", ".join(unique), fallback)
    return fallback


def verify_aws_identity(creds: "AWSCredentials", logger: logging.Logger) -> bool:
    """Confirms the temporary credentials actually authenticate before a whole plan runs."""
    try:
        session = boto3.Session(
            aws_access_key_id=creds.access_key_id,
            aws_secret_access_key=creds.secret_access_key,
            aws_session_token=creds.session_token or None,
            region_name=creds.region,
        )
        identity = session.client("sts").get_caller_identity()
        logger.info(
            "AWS credentials confirmed (account %s, %s).",
            identity.get("Account", "?"),
            (identity.get("Arn") or "?").split("/")[-1],
        )
        return True
    except Exception as exc:
        logger.warning(
            "The temporary AWS credentials did not authenticate before running tasks (%s). "
            "Tasks will most likely fail; re-open the lab if the sandbox expired.",
            exc,
        )
        return False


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
        prompt = f"Target AWS Region: {region}\n\nLab Instructions (Markdown):\n---\n{clean_md}\n---"
        raw_json = self.llm.generate_json(
            PLANNER_SYSTEM_PROMPT,
            prompt,
            json_schema=ExecutionPlan.model_json_schema(),
        )
        try:
            plan = parse_execution_plan(raw_json)
        except Exception as exc:
            # Small local models sometimes answer with prose or a truncated object. Ask once more
            # for a compact plan before giving up on a lab that is already open.
            logger.warning(
                "Planner reply from %s (%s) was not a usable plan (%s); asking once for compact JSON.",
                self.config.llm_provider,
                self.config.llm_model,
                exc,
            )
            retry_json = self.llm.generate_json(
                PLANNER_SYSTEM_PROMPT,
                f"{prompt}\n\nYour previous reply could not be parsed as an execution plan. "
                f"Reply with exactly ONE JSON object matching the schema, at most 8 tasks, "
                "no prose and no code fence.",
                json_schema=ExecutionPlan.model_json_schema(),
            )
            try:
                plan = parse_execution_plan(retry_json)
            except Exception as retry_exc:
                raise LLMConfigurationError(
                    f"{self.config.llm_provider} ({self.config.llm_model}) did not return a usable execution plan: "
                    f"{retry_exc}. The reply was not valid JSON or was cut off mid-object. "
                    "Try a larger LLM_MODEL, or a model that follows JSON instructions more closely."
                ) from retry_exc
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

    def _announce(self, text: str, reason: Optional[str] = None) -> None:
        """Prints a step plainly and speaks it, so a run reads like progress instead of a log."""
        print(text, flush=True)
        self.narrator.say(text, reason)

    def _how_to_do(self, task: LabTask) -> str:
        """One sentence on the action itself, so a step explains how as well as why."""
        if task.execution_mode == "console_ui":
            steps = [s.strip() for s in task.ui_fallback_steps if s.strip()]
            if steps:
                return "in the AWS console, " + ", then ".join(steps[:2])
            return "in the AWS console, following the lab's own wording"
        if task.aws_cli_commands:
            commands = [" ".join(c.split()) for c in task.aws_cli_commands]
            return "run " + ", then ".join(commands[:3])
        if task.boto3_calls:
            return "call " + ", then ".join(f"{c.service}.{c.method}" for c in task.boto3_calls[:3])
        return ""

    def _narrate_step(self, task: LabTask, position: int, total: int) -> None:
        """Announces a step with its reason and its action, printed and spoken."""
        why = " ".join((task.rationale or task.description or "").split())
        how = self._how_to_do(task)
        check = " ".join((task.expected_condition or "").split())

        print(f"[{position}/{total}] {task.title}", flush=True)
        if why:
            print(f"    why: {why}", flush=True)
        if how:
            print(f"    how: {how}", flush=True)

        spoken = [f"Step {position} of {total}. {task.title}."]
        if why:
            spoken.append(f"Why: {why}")
        if how:
            spoken.append(f"How: {how}.")
        if check:
            spoken.append(f"Success means {check}.")
        self.narrator.say(" ".join(spoken))

    def _narrate_result(
        self, task: LabTask, position: int, total: int, status: str, details: str
    ) -> None:
        """Says what happened, so a failed step is heard as failed rather than glossed over."""
        outcome = "passed" if status == "passed" else "did not pass"
        reason = " ".join((details or "").split())[:200]
        if status == "passed":
            self.narrator.say(f"Step {position} of {total} {outcome}", reason or None)
        else:
            self.narrator.say(
                f"Step {position} of {total} {outcome}",
                (f"{reason}. This task is not done, so the lab will not be submitted." if reason else "This task is not done, so the lab will not be submitted."),
            )

    @retry_on_transient(max_attempts=4, initial_delay=2.0, backoff=2.0)
    def _run_aws_cli(self, command: str, env: dict[str, str]) -> str:
        logger.info("Executing AWS CLI: %s", command)
        print(f"    $ {command}", flush=True)
        res = subprocess.run(command, shell=True, env=env, capture_output=True, text=True, check=True, timeout=300)
        return (res.stdout or "").strip()

    @retry_on_transient(max_attempts=4, initial_delay=2.0, backoff=2.0)
    def _run_boto3_call(self, call: Boto3Call, session: Optional[boto3.Session]) -> Any:
        logger.info("Executing boto3: %s.%s(%s)", call.service, call.method, call.kwargs)
        if session is None:
            raise RuntimeError("No boto3 session is available for this lab.")
        return getattr(session.client(call.service), call.method)(**call.kwargs)

    @staticmethod
    def _build_boto3_session(creds: AWSCredentials) -> Optional[boto3.Session]:
        """Builds a boto3 session without letting a bad region/profile abort the rest of the lab."""
        try:
            return boto3.Session(
                aws_access_key_id=creds.access_key_id,
                aws_secret_access_key=creds.secret_access_key,
                aws_session_token=creds.session_token,
                region_name=creds.region,
            )
        except Exception as exc:
            logger.error(
                "Could not create a boto3 session for region %r (%s); continuing with AWS CLI tasks only.",
                creds.region,
                exc,
            )
            return None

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

    def _safe_ui_fallback(self, aws_page: Optional[Page], task: LabTask) -> tuple[bool, str]:
        """Runs the console fallback without letting its own errors abort the remaining tasks."""
        try:
            return self._execute_console_ui_fallback(aws_page, task)
        except LLMConfigurationError as exc:
            logger.error("UI fallback for task %s cannot plan: %s", task.id, exc)
            return False, f"ui_fallback_unavailable: {exc}"
        except Exception as exc:
            logger.warning("UI fallback for task %s raised: %s", task.id, exc)
            return False, f"ui_fallback_error: {exc}"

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
    def _task_key(task: LabTask) -> str:
        """Identity of a task that survives re-planning.

        Task ids are LLM-assigned (task_1, task_2, ...), so a second plan for the same lab
        renumbers them and a resumed run would skip the wrong work. Hashing what the task
        actually does keeps the checkpoint valid across plans.
        """
        payload = json.dumps(
            {
                "title": task.title.strip(),
                "mode": task.execution_mode,
                "cli": list(task.aws_cli_commands),
                "boto3": [call.model_dump() for call in task.boto3_calls],
                "verify": task.verification_command,
            },
            sort_keys=True,
            default=str,
        )
        return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]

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
        try:
            checkpoint_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except OSError as exc:
            # A checkpoint is an optimization; losing it must never stop the run before Submit.
            logger.warning("Could not write checkpoint %s: %s", checkpoint_file, exc)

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
        session = self._build_boto3_session(creds)
        results: list[dict[str, Any]] = []
        total = len(plan.tasks)
        self._announce(f"Executing {total} task{'s' if total != 1 else ''} for '{plan.lab_title}'.")
        for position, task in enumerate(plan.tasks, start=1):
            task_key = self._task_key(task)
            # The task id is accepted too, so checkpoints written before stable keys still resume.
            if task_key in completed_ids or task.id in completed_ids:
                logger.info("--- Skipping already-passed task %s (checkpoint) ---", task.id)
                results.append({"id": task.id, "title": task.title, "rationale": task.rationale, "status": "passed", "details": "Resumed from checkpoint."})
                continue
            logger.info("--- Starting task %s: %s ---", task.id, task.title)
            self._narrate_step(task, position, total)
            status, details = "pending", ""
            try:
                if task.execution_mode == "console_ui":
                    ok, details = self._safe_ui_fallback(aws_console_page, task)
                    status = "passed" if ok else "failed"
                else:
                    outputs = [self._run_aws_cli(cmd, env) for cmd in task.aws_cli_commands]
                    for call in task.boto3_calls:
                        outputs.append(json.dumps(self._run_boto3_call(call, session), default=str)[:500])
                    verified, verify_out = self._verify_task(task, env)
                    if verified:
                        status, details = "passed", (verify_out or "\n".join(outputs)[:500])
                    else:
                        ok, fb = self._safe_ui_fallback(aws_console_page, task)
                        status = "passed" if ok else "failed"
                        details = f"verify={verify_out}; ui_fallback={fb}"
            except Exception as exc:
                logger.error("Task %s failed: %s", task.id, exc)
                ok, fb = self._safe_ui_fallback(aws_console_page, task)
                status = "passed" if ok else "failed"
                details = f"api_error={exc}; ui_fallback={fb}"
            if status == "passed":
                self._save_checkpoint(checkpoint_file, lab_key or plan.lab_title, task_key)
            results.append({"id": task.id, "title": task.title, "rationale": task.rationale, "status": status, "details": details})
            logger.info("Task %s finished with status=%s", task.id, status)
            # Spoken only: the terminal already shows the command output for this task.
            self._narrate_result(task, position, total, status, details)
        return results

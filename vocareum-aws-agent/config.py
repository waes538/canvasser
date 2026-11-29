from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:
    def load_dotenv(*args, **kwargs):
        """Fallback no-op if python-dotenv is not installed."""
        return None


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    """Reads an integer environment variable, raising a clear message instead of a bare ValueError."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name}={raw!r} is not a whole number. Unset it or use an integer.") from exc
    if value < minimum:
        raise ValueError(f"{name}={value} must be at least {minimum}.")
    return value


@dataclass(frozen=True)
class AgentConfig:
    canvas_modules_url: str
    lab_start_timeout_sec: int
    poll_interval_sec: int
    browser_session_dir: Path
    screenshots_dir: Path
    logs_dir: Path
    results_file: Path
    llm_provider: str
    llm_model: str
    gemini_api_key: str
    openai_api_key: str
    anthropic_api_key: str
    ollama_base_url: str
    aws_default_region: str
    headless: bool = False
    voice_enabled: bool = True
    voice_rate: int = 185
    voice_name: str = ""

    @classmethod
    def from_env(
        cls,
        env_path: str | Path | None = None,
        headless: bool = False,
        voice_enabled: bool | None = None,
    ) -> "AgentConfig":
        # The README keeps the agent's .env next to this module, while run_lab.py is usually
        # started from the repository root, so try the requested path first and then fall back.
        candidates = [Path(env_path) if env_path is not None else Path(".env")]
        candidates.append(Path(__file__).resolve().parent / ".env")
        for candidate in candidates:
            if candidate.is_file():
                load_dotenv(dotenv_path=candidate, override=True)
                break

        # Local-first: a run needs no cloud key unless the operator asks for one.
        provider = os.getenv("LLM_PROVIDER", "ollama").strip().lower()
        default_models = {
            "gemini": "gemini-2.5-flash",
            "openai": "gpt-4o",
            "anthropic": "claude-3-5-sonnet-latest",
            # Matches the model the README tells people to pull.
            "ollama": "qwen2.5-coder:7b",
        }
        model = os.getenv("LLM_MODEL", "").strip() or default_models.get(provider, "qwen2.5-coder:7b")

        env_voice_enabled = os.getenv("VOICE_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}
        resolved_voice_enabled = env_voice_enabled if voice_enabled is None else voice_enabled

        return cls(
            canvas_modules_url=os.getenv(
                "CANVAS_MODULES_URL",
                "https://awsrestart.instructure.com/courses/4661/modules",
            ).strip(),
            lab_start_timeout_sec=_env_int("LAB_START_TIMEOUT_SEC", 600, minimum=1),
            poll_interval_sec=_env_int("POLL_INTERVAL_SEC", 5, minimum=1),
            browser_session_dir=Path(os.getenv("BROWSER_SESSION_DIR", "./browser_session")),
            screenshots_dir=Path(os.getenv("SCREENSHOTS_DIR", "./screenshots")),
            logs_dir=Path(os.getenv("LOGS_DIR", "./logs")),
            results_file=Path(os.getenv("RESULTS_FILE", "./results.json")),
            llm_provider=provider,
            llm_model=model,
            gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
            openai_api_key=os.getenv("OPENAI_API_KEY", "").strip(),
            anthropic_api_key=os.getenv("ANTHROPIC_API_KEY", "").strip(),
            ollama_base_url=os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").strip(),
            aws_default_region=os.getenv("AWS_DEFAULT_REGION", "us-east-1").strip(),
            # The CLI flag wins, but HEADLESS=true in the environment must also work: it is what the
            # "no display" diagnostic tells people to set.
            headless=headless or os.getenv("HEADLESS", "").strip().lower() in {"1", "true", "yes", "on"},
            voice_enabled=resolved_voice_enabled,
            voice_rate=_env_int("VOICE_RATE", 185, minimum=1),
            voice_name=os.getenv("VOICE_NAME", "").strip(),
        )

    def ensure_directories(self) -> None:
        self.browser_session_dir.mkdir(parents=True, exist_ok=True)
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        if self.results_file.parent != Path("."):
            self.results_file.parent.mkdir(parents=True, exist_ok=True)


def setup_logging(logs_dir: Path, level: int = logging.INFO) -> logging.Logger:
    logs_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    log_file = logs_dir / f"agent_{timestamp}.log"

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    root_logger = logging.getLogger("vocareum_agent")
    root_logger.setLevel(level)
    for handler in list(root_logger.handlers):
        root_logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    root_logger.addHandler(console_handler)

    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setFormatter(formatter)
    root_logger.addHandler(file_handler)

    return root_logger

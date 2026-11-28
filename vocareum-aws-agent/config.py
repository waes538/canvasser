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
        if env_path is not None:
            load_dotenv(dotenv_path=env_path, override=True)
        else:
            load_dotenv(override=True)

        provider = os.getenv("LLM_PROVIDER", "gemini").strip().lower()
        default_models = {
            "gemini": "gemini-2.5-flash",
            "openai": "gpt-4o",
            "anthropic": "claude-3-5-sonnet-latest",
            "ollama": "llama3.1",
        }
        model = os.getenv("LLM_MODEL", "").strip() or default_models.get(provider, "gemini-2.5-flash")

        env_voice_enabled = os.getenv("VOICE_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}
        resolved_voice_enabled = env_voice_enabled if voice_enabled is None else voice_enabled

        return cls(
            canvas_modules_url=os.getenv(
                "CANVAS_MODULES_URL",
                "https://awsrestart.instructure.com/courses/4661/modules",
            ).strip(),
            lab_start_timeout_sec=int(os.getenv("LAB_START_TIMEOUT_SEC", "600")),
            poll_interval_sec=int(os.getenv("POLL_INTERVAL_SEC", "5")),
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
            headless=headless,
            voice_enabled=resolved_voice_enabled,
            voice_rate=int(os.getenv("VOICE_RATE", "185")),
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
    root_logger.handlers.clear()

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    root_logger.addHandler(console_handler)

    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setFormatter(formatter)
    root_logger.addHandler(file_handler)

    return root_logger

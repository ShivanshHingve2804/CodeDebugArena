"""Default free cloud model registry and blind-test OpenAI-compatible client."""

from __future__ import annotations

import ast
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from openai import AsyncOpenAI

CHALLENGES_ROOT = Path(__file__).resolve().parent.parent / "challenges"
ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
MODEL_TIMEOUT_SECONDS = 60.0


def load_dotenv_file(env_path: Path | None = None) -> None:
    """Load key=value pairs from .env into os.environ without overriding existing vars."""
    target = env_path or ENV_FILE
    if not target.is_file():
        return
    for raw_line in target.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and value and not os.environ.get(key):
            os.environ[key] = value


@dataclass(frozen=True)
class ModelSpec:
    """Static definition of a default public benchmark model."""

    key: str
    short_label: str
    label: str
    provider: str
    model_env: str
    default_model: str
    api_key_env: str
    base_url_env: str
    default_base_url: str


@dataclass(frozen=True)
class ResolvedModelConfig:
    """Runtime configuration resolved from environment variables."""

    key: str
    short_label: str
    label: str
    provider: str
    model_name: str
    base_url: str
    api_key: str

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "short_label": self.short_label,
            "label": self.label,
            "provider": self.provider,
            "model_name": self.model_name,
            "base_url": self.base_url,
            "configured": self.configured,
        }


@dataclass(frozen=True)
class ModelCallResult:
    """Result of one blind-test model completion."""

    model_name: str
    code: str
    syntax_error: str | None
    latency_ms: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    raw_preview: str


MODEL_SPECS: dict[str, ModelSpec] = {
    "gemini": ModelSpec(
        key="gemini",
        short_label="Gemini 3.8 Flash",
        label="Gemini 3.8 Flash (Google AI Studio Free)",
        provider="Google AI Studio",
        model_env="GEMINI_DEMO_MODEL",
        default_model="gemini-3.8-flash",
        api_key_env="GEMINI_API_KEY",
        base_url_env="GEMINI_BASE_URL",
        default_base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
    ),
    "groq": ModelSpec(
        key="groq",
        short_label="GPT-OSS 120B",
        label="GPT-OSS 120B (Groq Free)",
        provider="Groq",
        model_env="GROQ_DEMO_MODEL",
        default_model="openai/gpt-oss-120b",
        api_key_env="GROQ_API_KEY",
        base_url_env="GROQ_BASE_URL",
        default_base_url="https://api.groq.com/openai/v1",
    ),
}


def list_challenges() -> list[dict[str, Any]]:
    """Return ordered metadata for the 12 benchmark challenges."""
    if not CHALLENGES_ROOT.is_dir():
        return []
    dirs = sorted(
        (
            d
            for d in CHALLENGES_ROOT.iterdir()
            if d.is_dir() and not d.name.startswith("_") and d.name[:2].isdigit()
        ),
        key=lambda d: int(d.name[:2]),
    )
    items: list[dict[str, Any]] = []
    for directory in dirs:
        number = int(directory.name[:2])
        title = directory.name[3:].replace("_", " ").title()
        items.append(
            {
                "id": directory.name,
                "number": number,
                "code": f"C{number}",
                "name": title,
            }
        )
    return items


def get_challenge_dir(challenge_id: str) -> Path | None:
    """Resolve a validated challenge directory by exact ID."""
    if not challenge_id or "/" in challenge_id or "\\" in challenge_id or ".." in challenge_id:
        return None
    candidate = CHALLENGES_ROOT / challenge_id
    if candidate.is_dir() and (candidate / "buggy.py").is_file() and (candidate / "test_challenge.py").is_file():
        return candidate
    return None


def get_model_config(model_key: str) -> ResolvedModelConfig | None:
    """Resolve runtime environment settings for one registered model key."""
    spec = MODEL_SPECS.get(model_key)
    if not spec:
        return None
    model_name = os.environ.get(spec.model_env, "").strip() or spec.default_model
    api_key = os.environ.get(spec.api_key_env, "").strip()
    base_url = os.environ.get(spec.base_url_env, "").strip() or spec.default_base_url
    return ResolvedModelConfig(
        key=spec.key,
        short_label=spec.short_label,
        label=spec.label,
        provider=spec.provider,
        model_name=model_name,
        base_url=base_url,
        api_key=api_key,
    )


def list_models() -> list[dict[str, Any]]:
    """Return public metadata for all registered default models (never keys)."""
    configs = [get_model_config(key) for key in MODEL_SPECS]
    return [cfg.to_public_dict() for cfg in configs if cfg is not None]


def build_blind_prompt(challenge_id: str, buggy_source: str) -> list[dict[str, str]]:
    """Construct an OpenAI-compatible chat prompt containing ONLY buggy.py.

    Blind-test guarantee: test_challenge.py, fixed.py, and README.md are NEVER
    included in the model context.
    """
    system_prompt = (
        "You are an automated Python debugging agent. Inspect the provided `buggy.py` file, "
        "diagnose the defect(s), and return the complete corrected contents of `buggy.py` inside "
        "one ```python ... ``` code block. Preserve public names and signatures. "
        "Do not output diffs or extra prose outside the code block."
    )
    user_prompt = (
        f"Challenge: {challenge_id}\n\n"
        "Fix all defects in `buggy.py` and return the complete updated `buggy.py` file "
        "in a single Python fenced code block.\n\n"
        "```python\n"
        f"{buggy_source.rstrip()}\n"
        "```"
    )
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]


def extract_python_code(raw_content: str) -> tuple[str, str | None]:
    """Extract Python source from a completion and validate syntax with ast.parse."""
    match = re.search(
        r"```(?:python|py)?\s*\n(.*?)```",
        raw_content,
        flags=re.IGNORECASE | re.DOTALL,
    )
    source = (match.group(1) if match else raw_content).strip()
    if not source:
        return "", "Empty response from model."
    normalized = source + "\n"
    try:
        ast.parse(normalized)
        return normalized, None
    except SyntaxError as exc:
        return normalized, f"SyntaxError on line {exc.lineno}: {exc.msg}"


def _extract_text_content(message_content: Any) -> str:
    if isinstance(message_content, str):
        return message_content
    if isinstance(message_content, list):
        parts = []
        for item in message_content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
            elif hasattr(item, "text"):
                parts.append(str(getattr(item, "text", "")))
        return "\n".join(parts)
    return ""


async def call_model_blind(
    model_key: str,
    challenge_id: str,
    buggy_source: str,
    *,
    client_factory: Callable[..., Any] | None = None,
) -> ModelCallResult:
    """Invoke a configured free-tier OpenAI-compatible model with only buggy.py."""
    config = get_model_config(model_key)
    if config is None:
        raise ValueError(f"Unsupported model key: {model_key}")
    if not config.api_key:
        raise RuntimeError(
            f"Missing API key for {config.short_label} ({MODEL_SPECS[model_key].api_key_env}). "
            "Configure the server .env or use Instant Cached Replay."
        )

    messages = build_blind_prompt(challenge_id, buggy_source)
    factory = client_factory or AsyncOpenAI
    client = factory(
        api_key=config.api_key,
        base_url=config.base_url,
        timeout=MODEL_TIMEOUT_SECONDS,
        max_retries=1,
    )
    started = time.monotonic()
    try:
        response = await client.chat.completions.create(
            model=config.model_name,
            temperature=0,
            messages=messages,
        )
    finally:
        close_fn = getattr(client, "close", None)
        if callable(close_fn):
            maybe_coro = close_fn()
            if hasattr(maybe_coro, "__await__"):
                await maybe_coro

    latency_ms = max(1, round((time.monotonic() - started) * 1000))
    choices = getattr(response, "choices", None) or []
    if not choices:
        raise ValueError("Model returned no completion choices.")
    raw_content = _extract_text_content(getattr(choices[0].message, "content", ""))
    if not raw_content.strip():
        raise ValueError("Model returned an empty response.")

    code, syntax_error = extract_python_code(raw_content)
    usage = getattr(response, "usage", None)
    prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
    completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
    total_tokens = int(getattr(usage, "total_tokens", 0) or (prompt_tokens + completion_tokens))

    return ModelCallResult(
        model_name=config.model_name,
        code=code,
        syntax_error=syntax_error,
        latency_ms=latency_ms,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        raw_preview=raw_content[:600],
    )

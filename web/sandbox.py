"""Hardened Docker sandbox runner and failure diagnostics."""

from __future__ import annotations

import asyncio
import difflib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

SANDBOX_TIMEOUT_SECONDS = 15
DEFAULT_SANDBOX_IMAGE = "codedebugarena-sandbox:latest"


@dataclass(frozen=True)
class SandboxResult:
    """Outcome of running hidden pytest against a candidate buggy.py."""

    status: str  # passed | failed | timeout | agent_error
    failure_mode: str
    test_time_ms: int
    pytest_output: str
    exit_code: int | None


def sandbox_mode() -> str:
    """Return 'docker' (default hardened mode) or 'local' (explicit dev/test only)."""
    return os.environ.get("CDA_SANDBOX_MODE", "docker").strip().lower() or "docker"


def sandbox_image() -> str:
    return os.environ.get("CDA_SANDBOX_IMAGE", DEFAULT_SANDBOX_IMAGE).strip() or DEFAULT_SANDBOX_IMAGE


def runs_base_dir() -> Path:
    configured = os.environ.get("CDA_RUNS_DIR", "").strip()
    base = Path(configured) if configured else Path(tempfile.gettempdir()) / "cda_runs"
    base.mkdir(parents=True, exist_ok=True)
    return base


def host_runs_base_dir() -> str:
    """Host path corresponding to CDA_RUNS_DIR for Docker socket volume mounts."""
    configured = os.environ.get("CDA_HOST_RUNS_DIR", "").strip()
    if configured:
        return configured
    return str(runs_base_dir())


def compute_unified_diff(before: str, after: str, filename: str = "buggy.py") -> tuple[str, int]:
    """Generate a unified diff and count added/removed lines."""
    before_lines = before.splitlines()
    after_lines = after.splitlines()
    diff_lines = list(
        difflib.unified_diff(
            before_lines,
            after_lines,
            fromfile=f"a/{filename}",
            tofile=f"b/{filename}",
            lineterm="",
        )
    )
    lines_changed = sum(
        1
        for line in diff_lines
        if (line.startswith("+") and not line.startswith("+++"))
        or (line.startswith("-") and not line.startswith("---"))
    )
    return "\n".join(diff_lines), lines_changed


def classify_failure_mode(
    *,
    status: str,
    timed_out: bool = False,
    syntax_error: str | None = None,
    lines_changed: int = 0,
    pytest_output: str = "",
    error_message: str = "",
    sandbox_error: bool = False,
) -> str:
    """Assign a single clear failure-mode tag for dashboard inspection."""
    if status == "passed":
        return "PASS"
    if syntax_error or "SyntaxError:" in pytest_output or "IndentationError:" in pytest_output:
        return "SYNTAX_ERROR"
    if timed_out or status == "timeout":
        return "TIMEOUT_15S"
    if sandbox_error:
        return "SANDBOX_ERROR"
    if status == "agent_error" or error_message.startswith("Model API"):
        return "API_ERROR"
    if lines_changed == 0:
        return "NO_CHANGE"
    if (
        "AssertionError" in pytest_output
        or re.search(r"\b\d+\s+failed\b", pytest_output)
        or "FAILED " in pytest_output
    ):
        return "ASSERTION_FAILURE"
    return "RUNTIME_ERROR"


def build_docker_command(container_name: str, host_run_dir: str, image: str | None = None) -> list[str]:
    """Construct the hardened non-root, read-only, network-disabled docker run CLI."""
    resolved_image = image or sandbox_image()
    return [
        "docker",
        "run",
        "--rm",
        "--init",
        "--name",
        container_name,
        "--user",
        "10001:10001",
        "--read-only",
        "--network=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--cpus=0.5",
        "--memory=256m",
        "--pids-limit=64",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,size=32m",
        "-v",
        f"{host_run_dir}:/work:ro",
        "-e",
        "CHALLENGE_TARGET=buggy",
        "-e",
        "PYTHONDONTWRITEBYTECODE=1",
        "-e",
        "HOME=/tmp",
        "-e",
        "TMPDIR=/tmp",
        resolved_image,
        "python",
        "-m",
        "pytest",
        "-p",
        "no:cacheprovider",
        "/work/test_challenge.py",
        "-q",
        "--tb=short",
        "--import-mode=importlib",
    ]


def _force_remove_container(container_name: str) -> None:
    try:
        subprocess.run(
            ["docker", "rm", "-f", container_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def _decode_stream(data: str | bytes | None) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data


def _run_docker_sync(
    run_id: str,
    candidate_code: str,
    test_source: bytes,
    lines_changed: int,
    syntax_error: str | None,
) -> SandboxResult:
    base_dir = runs_base_dir()
    run_dir = base_dir / f"run_{run_id}"
    run_dir.mkdir(parents=True, exist_ok=True)
    base_host = host_runs_base_dir().rstrip("/\\")
    host_dir = f"{base_host}/run_{run_id}"
    container_name = f"cda-sbx-{run_id}"
    started = time.monotonic()

    try:
        buggy_path = run_dir / "buggy.py"
        test_path = run_dir / "test_challenge.py"
        buggy_path.write_text(candidate_code, encoding="utf-8")
        test_path.write_bytes(test_source)
        for path, mode in ((run_dir, 0o755), (buggy_path, 0o644), (test_path, 0o644)):
            try:
                os.chmod(path, mode)
            except OSError:
                pass

        cmd = build_docker_command(container_name, host_dir)
        try:
            completed = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=SANDBOX_TIMEOUT_SECONDS,
                check=False,
            )
            elapsed_ms = max(1, round((time.monotonic() - started) * 1000))
            output = (completed.stdout + "\n" + completed.stderr).strip()
            if completed.returncode == 0:
                return SandboxResult(
                    status="passed",
                    failure_mode="PASS",
                    test_time_ms=elapsed_ms,
                    pytest_output=output[-4000:] or "All hidden tests passed.",
                    exit_code=0,
                )
            docker_infra_error = (
                "docker: Error response from daemon" in output
                or "Cannot connect to the Docker daemon" in output
                or "Unable to find image" in output
            )
            status = "agent_error" if docker_infra_error else "failed"
            failure_mode = classify_failure_mode(
                status=status,
                syntax_error=syntax_error,
                lines_changed=lines_changed,
                pytest_output=output,
                sandbox_error=docker_infra_error,
            )
            return SandboxResult(
                status=status,
                failure_mode=failure_mode,
                test_time_ms=elapsed_ms,
                pytest_output=output[-4000:] or f"Sandbox exited with code {completed.returncode}.",
                exit_code=completed.returncode,
            )
        except subprocess.TimeoutExpired as exc:
            _force_remove_container(container_name)
            elapsed_ms = max(1, round((time.monotonic() - started) * 1000))
            partial = (_decode_stream(exc.stdout) + "\n" + _decode_stream(exc.stderr)).strip()
            msg = f"Sandbox exceeded {SANDBOX_TIMEOUT_SECONDS}s hard timeout."
            if partial:
                msg = f"{msg}\n\n{partial[-3000:]}"
            return SandboxResult(
                status="timeout",
                failure_mode="TIMEOUT_15S",
                test_time_ms=elapsed_ms,
                pytest_output=msg,
                exit_code=None,
            )
        except FileNotFoundError:
            elapsed_ms = max(1, round((time.monotonic() - started) * 1000))
            return SandboxResult(
                status="agent_error",
                failure_mode="SANDBOX_ERROR",
                test_time_ms=elapsed_ms,
                pytest_output="Docker CLI executable was not found in the API environment.",
                exit_code=None,
            )
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)


def _run_local_sync(
    run_id: str,
    candidate_code: str,
    test_source: bytes,
    lines_changed: int,
    syntax_error: str | None,
) -> SandboxResult:
    """Explicit dev/test runner when CDA_SANDBOX_MODE=local (never default)."""
    base_dir = runs_base_dir()
    run_dir = base_dir / f"run_{run_id}"
    run_dir.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    try:
        (run_dir / "buggy.py").write_text(candidate_code, encoding="utf-8")
        (run_dir / "test_challenge.py").write_bytes(test_source)
        env = os.environ.copy()
        env["CHALLENGE_TARGET"] = "buggy"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        try:
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-p",
                    "no:cacheprovider",
                    "test_challenge.py",
                    "-q",
                    "--tb=short",
                    "--import-mode=importlib",
                ],
                cwd=run_dir,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=SANDBOX_TIMEOUT_SECONDS,
                check=False,
            )
            elapsed_ms = max(1, round((time.monotonic() - started) * 1000))
            output = (completed.stdout + "\n" + completed.stderr).strip()
            if completed.returncode == 0:
                return SandboxResult(
                    status="passed",
                    failure_mode="PASS",
                    test_time_ms=elapsed_ms,
                    pytest_output=output[-4000:] or "All hidden tests passed.",
                    exit_code=0,
                )
            failure_mode = classify_failure_mode(
                status="failed",
                syntax_error=syntax_error,
                lines_changed=lines_changed,
                pytest_output=output,
            )
            return SandboxResult(
                status="failed",
                failure_mode=failure_mode,
                test_time_ms=elapsed_ms,
                pytest_output=output[-4000:] or f"Tests exited with code {completed.returncode}.",
                exit_code=completed.returncode,
            )
        except subprocess.TimeoutExpired as exc:
            elapsed_ms = max(1, round((time.monotonic() - started) * 1000))
            partial = (_decode_stream(exc.stdout) + "\n" + _decode_stream(exc.stderr)).strip()
            msg = f"Tests exceeded {SANDBOX_TIMEOUT_SECONDS}s hard timeout."
            if partial:
                msg = f"{msg}\n\n{partial[-3000:]}"
            return SandboxResult(
                status="timeout",
                failure_mode="TIMEOUT_15S",
                test_time_ms=elapsed_ms,
                pytest_output=msg,
                exit_code=None,
            )
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)


async def evaluate_in_sandbox(
    run_id: str,
    candidate_code: str,
    test_source: bytes,
    *,
    lines_changed: int,
    syntax_error: str | None,
) -> SandboxResult:
    """Evaluate a candidate buggy.py against hidden test_challenge.py."""
    if sandbox_mode() == "local":
        return await asyncio.to_thread(
            _run_local_sync, run_id, candidate_code, test_source, lines_changed, syntax_error
        )
    return await asyncio.to_thread(
        _run_docker_sync, run_id, candidate_code, test_source, lines_changed, syntax_error
    )

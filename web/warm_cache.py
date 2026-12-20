"""Pre-populate SQLite with real blind-test evaluations for Instant Cached Replay."""

from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from web.db import ArenaStore, utc_now
from web.models import call_model_blind, get_model_config, list_challenges, load_dotenv_file, MODEL_SPECS
from web.sandbox import compute_unified_diff, evaluate_in_sandbox


async def warm_all(*, overwrite: bool = False) -> int:
    load_dotenv_file()
    store = ArenaStore()
    challenges = list_challenges()
    total_written = 0

    for model_key in MODEL_SPECS:
        cfg = get_model_config(model_key)
        if not cfg or not cfg.configured:
            print(f"[skip] {model_key}: API key not configured.")
            continue

        for ch in challenges:
            if not overwrite and store.get_latest_cached_run(model_key, ch["id"]):
                print(f"[cached] {model_key} x {ch['id']} already exists.")
                continue

            challenge_dir = REPO_ROOT / "challenges" / ch["id"]
            before_code = (challenge_dir / "buggy.py").read_text(encoding="utf-8")
            test_bytes = (challenge_dir / "test_challenge.py").read_bytes()
            run_id = uuid.uuid4().hex[:12]
            events = [
                {
                    "seq": 1,
                    "type": "log",
                    "phase": "accepted",
                    "message": f"Warm-cache run {run_id} for {cfg.short_label} on {ch['id']}.",
                    "timestamp": utc_now(),
                },
                {
                    "seq": 2,
                    "type": "log",
                    "phase": "prompting_model",
                    "message": f"Sending blind prompt to {cfg.model_name} (buggy.py only; test_challenge.py withheld).",
                    "timestamp": utc_now(),
                },
            ]

            try:
                model_res = await call_model_blind(model_key, ch["id"], before_code)
            except Exception as exc:
                print(f"[error] {model_key} x {ch['id']}: {exc}")
                continue

            unified_diff, lines_changed = compute_unified_diff(before_code, model_res.code)
            events.append(
                {
                    "seq": 3,
                    "type": "log",
                    "phase": "model_responded",
                    "message": f"Model responded in {model_res.latency_ms} ms ({model_res.total_tokens} tokens, {lines_changed} lines changed).",
                    "timestamp": utc_now(),
                }
            )
            events.append(
                {
                    "seq": 4,
                    "type": "log",
                    "phase": "sandbox_running",
                    "message": "Evaluating patch + injected test_challenge.py inside hardened sandbox…",
                    "timestamp": utc_now(),
                }
            )
            sandbox_res = await evaluate_in_sandbox(
                run_id,
                model_res.code,
                test_bytes,
                lines_changed=lines_changed,
                syntax_error=model_res.syntax_error,
            )
            events.append(
                {
                    "seq": 5,
                    "type": "done",
                    "phase": "completed",
                    "message": f"Verdict: {sandbox_res.status.upper()} ({sandbox_res.failure_mode}) in {sandbox_res.test_time_ms} ms.",
                    "status": sandbox_res.status,
                    "failure_mode": sandbox_res.failure_mode,
                    "timestamp": utc_now(),
                }
            )
            store.create_run(
                {
                    "id": run_id,
                    "mode": "live",
                    "model_key": model_key,
                    "model_name": model_res.model_name,
                    "challenge_id": ch["id"],
                    "status": sandbox_res.status,
                    "failure_mode": sandbox_res.failure_mode,
                    "latency_ms": model_res.latency_ms,
                    "test_time_ms": sandbox_res.test_time_ms,
                    "prompt_tokens": model_res.prompt_tokens,
                    "completion_tokens": model_res.completion_tokens,
                    "total_tokens": model_res.total_tokens,
                    "lines_changed": lines_changed,
                    "before_code": before_code,
                    "after_code": model_res.code,
                    "unified_diff": unified_diff,
                    "pytest_output": sandbox_res.pytest_output,
                    "error_message": "" if sandbox_res.status == "passed" else sandbox_res.pytest_output,
                    "events": events,
                    "created_at": utc_now(),
                    "finished_at": utc_now(),
                }
            )
            total_written += 1
            print(f"[done] {model_key} x {ch['id']} -> {sandbox_res.status} ({sandbox_res.failure_mode})")

    print(f"Warm cache complete: {total_written} new runs recorded.")
    return 0


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Pre-populate SQLite cache with real model runs.")
    parser.add_argument("--overwrite", action="store_true", help="Re-run even if a cached live run exists.")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(warm_all(overwrite=args.overwrite)))


if __name__ == "__main__":
    main()

"""Public zero-login FastAPI benchmark server with rate limiting, concurrency cap, and SSE."""

from __future__ import annotations

import asyncio
import json
import math
import os
import sys
import threading
import time
import uuid
from collections import defaultdict, deque
from pathlib import Path
from typing import Any, Callable, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from web.db import ArenaStore, utc_now
from web.models import (
    call_model_blind,
    get_challenge_dir,
    get_model_config,
    list_challenges,
    list_models,
    load_dotenv_file,
)
from web.sandbox import (
    SandboxResult,
    compute_unified_diff,
    evaluate_in_sandbox,
    sandbox_mode,
)

WEB_ROOT = Path(__file__).resolve().parent
DEFAULT_RATE_LIMIT_MAX = 3
DEFAULT_RATE_LIMIT_WINDOW_SECONDS = 600
MAX_LIVE_CONCURRENCY = 2


class RunRequest(BaseModel):
    """Request payload for single or multi-model / multi-challenge evaluations."""

    model_key: Literal["gemini", "groq"] | None = None
    model_keys: list[Literal["gemini", "groq"]] | None = None
    challenge_id: str | None = None
    challenge_ids: list[str] | None = None
    mode: Literal["live", "replay"] = "live"


class SlidingWindowRateLimiter:
    """Thread-safe per-IP sliding-window rate limiter."""

    def __init__(self, max_requests: int, window_seconds: int) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check_and_consume(self, key: str, *, now: float | None = None) -> tuple[bool, int]:
        ts = now if now is not None else time.monotonic()
        cutoff = ts - self.window_seconds
        with self._lock:
            bucket = self._hits[key]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.max_requests:
                retry_after = max(1, math.ceil(bucket[0] + self.window_seconds - ts))
                return False, retry_after
            bucket.append(ts)
            if len(self._hits) > 2048:
                stale = [k for k, v in self._hits.items() if not v or v[-1] <= cutoff]
                for stale_key in stale:
                    self._hits.pop(stale_key, None)
            return True, 0


def _trust_proxy() -> bool:
    return os.environ.get("CDA_TRUST_PROXY", "0").strip().lower() in {"1", "true", "yes"}


def extract_client_ip(request: Request) -> str:
    """Resolve visitor IP, respecting X-Forwarded-For when behind Caddy."""
    if _trust_proxy():
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            first = forwarded.split(",")[0].strip()
            if first:
                return first
        real_ip = request.headers.get("x-real-ip", "").strip()
        if real_ip:
            return real_ip
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


class EventBus:
    """In-memory pub/sub paired with SQLite event history for race-free SSE."""

    def __init__(self) -> None:
        self._subscribers: dict[str, list[asyncio.Queue[dict[str, Any]]]] = defaultdict(list)

    def subscribe(self, run_id: str) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._subscribers[run_id].append(queue)
        return queue

    def unsubscribe(self, run_id: str, queue: asyncio.Queue[dict[str, Any]]) -> None:
        subs = self._subscribers.get(run_id)
        if not subs:
            return
        try:
            subs.remove(queue)
        except ValueError:
            pass
        if not subs:
            self._subscribers.pop(run_id, None)

    def publish(self, run_id: str, event: dict[str, Any]) -> None:
        for queue in list(self._subscribers.get(run_id, ())):
            queue.put_nowait(event)


def _format_sse(event_name: str, payload: dict[str, Any]) -> str:
    data = json.dumps(payload, ensure_ascii=False)
    return f"event: {event_name}\ndata: {data}\n\n"


def create_app(
    *,
    db_path: Path | str | None = None,
    client_factory: Callable[..., Any] | None = None,
    sandbox_runner: Callable[..., Any] | None = None,
    rate_limit_max: int | None = None,
    rate_limit_window_s: int | None = None,
) -> FastAPI:
    """Build and configure the FastAPI benchmark application."""
    if "pytest" not in sys.modules and "PYTEST_CURRENT_TEST" not in os.environ:
        load_dotenv_file()
    store = ArenaStore(db_path=db_path)
    bus = EventBus()
    rl_max = (
        rate_limit_max
        if rate_limit_max is not None
        else int(os.environ.get("CDA_RATE_LIMIT_MAX", str(DEFAULT_RATE_LIMIT_MAX)))
    )
    rl_window = (
        rate_limit_window_s
        if rate_limit_window_s is not None
        else int(os.environ.get("CDA_RATE_LIMIT_WINDOW_SECONDS", str(DEFAULT_RATE_LIMIT_WINDOW_SECONDS)))
    )
    rate_limiter = SlidingWindowRateLimiter(rl_max, rl_window)
    evaluate_fn = sandbox_runner or evaluate_in_sandbox

    app = FastAPI(
        title="CodeDebugArena Public Benchmark",
        version="2.0.0",
        docs_url="/api/docs",
        redoc_url=None,
    )
    app.state.store = store
    app.state.bus = bus
    app.state.rate_limiter = rate_limiter
    app.state.semaphore = None
    app.state.tasks: set[asyncio.Task[Any]] = set()

    def _get_semaphore() -> asyncio.Semaphore:
        if app.state.semaphore is None:
            app.state.semaphore = asyncio.Semaphore(MAX_LIVE_CONCURRENCY)
        return app.state.semaphore

    def _record_event(
        run_id: str,
        *,
        seq: int,
        event_type: str,
        phase: str,
        message: str,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        event = {
            "seq": seq,
            "type": event_type,
            "phase": phase,
            "message": message,
            "timestamp": utc_now(),
        }
        if extra:
            event.update(extra)
        store.append_event(run_id, event)
        bus.publish(run_id, event)
        return event

    def _record_batch_event(
        batch_id: str,
        seq_counter: list[int],
        *,
        event_type: str,
        phase: str,
        message: str,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        seq_counter[0] += 1
        event = {
            "seq": seq_counter[0],
            "type": event_type,
            "phase": phase,
            "message": message,
            "timestamp": utc_now(),
        }
        if extra:
            event.update(extra)
        store.append_batch_event(batch_id, event)
        bus.publish(batch_id, event)
        return event

    async def _execute_live_run(
        run_id: str,
        model_key: str,
        challenge_dir: Path,
        before_code: str,
        *,
        batch_id: str | None = None,
        batch_seq: list[int] | None = None,
        total_pairs: int = 1,
    ) -> None:
        seq = 1
        semaphore = _get_semaphore()
        cfg = get_model_config(model_key)
        short_label = cfg.short_label if cfg else model_key
        ch_code = f"C{int(challenge_dir.name[:2])}"
        prefix = f"[{short_label} · {ch_code}] "

        def emit_both(event_type: str, phase: str, message: str, extra: dict[str, Any] | None = None) -> None:
            nonlocal seq
            seq += 1
            _record_event(
                run_id,
                seq=seq,
                event_type=event_type,
                phase=phase,
                message=message,
                extra=extra,
            )
            if batch_id and batch_seq is not None:
                if event_type == "done":
                    status_val = (extra or {}).get("status", "failed")
                    failure_val = (extra or {}).get("failure_mode", "NONE")
                    progress = store.record_batch_child(
                        batch_id, run_id, passed=(status_val == "passed")
                    )
                    _record_batch_event(
                        batch_id,
                        batch_seq,
                        event_type="pair_done",
                        phase=phase,
                        message=prefix + message,
                        extra={
                            "child_run_id": run_id,
                            "model_key": model_key,
                            "challenge_id": challenge_dir.name,
                            "status": status_val,
                            "failure_mode": failure_val,
                            "completed_pairs": progress["completed_pairs"],
                            "passed_pairs": progress["passed_pairs"],
                            "total_pairs": total_pairs,
                        },
                    )
                else:
                    _record_batch_event(
                        batch_id,
                        batch_seq,
                        event_type="log",
                        phase=phase,
                        message=prefix + message,
                    )

        try:
            if semaphore.locked():
                emit_both(
                    "log",
                    "queued",
                    f"All {MAX_LIVE_CONCURRENCY} live sandbox slots are busy; waiting in queue…",
                )

            async with semaphore:
                model_name = cfg.model_name if cfg else model_key
                store.update_run(run_id, status="running")
                emit_both(
                    "log",
                    "prompting_model",
                    f"Sending blind prompt to {model_name} (buggy.py only; test_challenge.py withheld).",
                )

                try:
                    model_result = await call_model_blind(
                        model_key,
                        challenge_dir.name,
                        before_code,
                        client_factory=client_factory,
                    )
                except Exception as exc:
                    err_msg = f"Model API error: {exc}"
                    store.update_run(
                        run_id,
                        status="agent_error",
                        failure_mode="API_ERROR",
                        error_message=err_msg,
                        finished_at=utc_now(),
                    )
                    emit_both(
                        "done",
                        "completed",
                        err_msg,
                        {"status": "agent_error", "failure_mode": "API_ERROR"},
                    )
                    return

                after_code = model_result.code
                unified_diff, lines_changed = compute_unified_diff(before_code, after_code)
                store.update_run(
                    run_id,
                    model_name=model_result.model_name,
                    latency_ms=model_result.latency_ms,
                    prompt_tokens=model_result.prompt_tokens,
                    completion_tokens=model_result.completion_tokens,
                    total_tokens=model_result.total_tokens,
                    lines_changed=lines_changed,
                    after_code=after_code,
                    unified_diff=unified_diff,
                )
                syntax_note = f" · {model_result.syntax_error}" if model_result.syntax_error else ""
                emit_both(
                    "log",
                    "model_responded",
                    (
                        f"Model responded in {model_result.latency_ms} ms "
                        f"({model_result.total_tokens} tokens, {lines_changed} lines changed){syntax_note}."
                    ),
                )

                emit_both(
                    "log",
                    "sandbox_running",
                    (
                        "Injecting hidden test_challenge.py into isolated "
                        f"{sandbox_mode()} sandbox (non-root 10001, read-only, --network=none, 15s limit)…"
                    ),
                )

                test_bytes = (challenge_dir / "test_challenge.py").read_bytes()
                sandbox_res: SandboxResult = await evaluate_fn(
                    run_id,
                    after_code,
                    test_bytes,
                    lines_changed=lines_changed,
                    syntax_error=model_result.syntax_error,
                )
                store.update_run(
                    run_id,
                    status=sandbox_res.status,
                    failure_mode=sandbox_res.failure_mode,
                    test_time_ms=sandbox_res.test_time_ms,
                    pytest_output=sandbox_res.pytest_output,
                    error_message="" if sandbox_res.status == "passed" else sandbox_res.pytest_output,
                    finished_at=utc_now(),
                )
                emit_both(
                    "done",
                    "completed",
                    (
                        f"Verdict: {sandbox_res.status.upper()} ({sandbox_res.failure_mode}) "
                        f"in {sandbox_res.test_time_ms} ms."
                    ),
                    {
                        "status": sandbox_res.status,
                        "failure_mode": sandbox_res.failure_mode,
                    },
                )
        except Exception as exc:
            err_msg = f"Unexpected runner error: {exc}"
            store.update_run(
                run_id,
                status="agent_error",
                failure_mode="SANDBOX_ERROR",
                error_message=err_msg,
                finished_at=utc_now(),
            )
            emit_both(
                "done",
                "completed",
                err_msg,
                {"status": "agent_error", "failure_mode": "SANDBOX_ERROR"},
            )

    async def _execute_replay_run(run_id: str, cached_run: dict[str, Any]) -> None:
        base_events = cached_run.get("events") or []
        seq = 1
        await asyncio.sleep(0.05)
        for ev in base_events:
            if ev.get("type") == "done":
                continue
            seq += 1
            _record_event(
                run_id,
                seq=seq,
                event_type="log",
                phase=ev.get("phase", "replay"),
                message=f"[CACHED REPLAY] {ev.get('message', '')}",
            )
            await asyncio.sleep(0.06)

        seq += 1
        _record_event(
            run_id,
            seq=seq,
            event_type="done",
            phase="completed",
            message=(
                f"[CACHED REPLAY] Verdict: {cached_run['status'].upper()} "
                f"({cached_run['failure_mode']}) · 0 API tokens spent."
            ),
            extra={
                "status": cached_run["status"],
                "failure_mode": cached_run["failure_mode"],
                "source_run_id": cached_run["id"],
            },
        )

    async def _execute_live_batch(
        batch_id: str,
        items: list[tuple[str, str, Path, str]],
        batch_seq: list[int],
    ) -> None:
        total = len(items)
        tasks = [
            asyncio.create_task(
                _execute_live_run(
                    run_id,
                    model_key,
                    ch_dir,
                    before_code,
                    batch_id=batch_id,
                    batch_seq=batch_seq,
                    total_pairs=total,
                )
            )
            for run_id, model_key, ch_dir, before_code in items
        ]
        await asyncio.gather(*tasks, return_exceptions=True)
        batch = store.update_batch(batch_id, status="complete", finished_at=utc_now()) or {}
        passed = int(batch.get("passed_pairs", 0))
        completed = int(batch.get("completed_pairs", total))
        last_child = (batch.get("child_run_ids") or [None])[-1]
        _record_batch_event(
            batch_id,
            batch_seq,
            event_type="done",
            phase="completed",
            message=f"Suite complete: {passed}/{completed} passed across {total} selected pairs.",
            extra={
                "status": "passed" if passed == total else "failed",
                "passed_pairs": passed,
                "completed_pairs": completed,
                "total_pairs": total,
                "last_run_id": last_child,
            },
        )

    async def _execute_replay_batch(
        batch_id: str,
        replay_items: list[tuple[str, str, str, dict[str, Any] | None]],
        batch_seq: list[int],
    ) -> None:
        total = len(replay_items)
        await asyncio.sleep(0.05)
        last_child = None
        for replay_id, model_key, ch_id, cached in replay_items:
            cfg = get_model_config(model_key)
            short_label = cfg.short_label if cfg else model_key
            ch_code = f"C{int(ch_id[:2])}"
            if cached is None:
                progress = store.record_batch_child(batch_id, None, passed=False)
                _record_batch_event(
                    batch_id,
                    batch_seq,
                    event_type="pair_done",
                    phase="replay_skip",
                    message=f"[{short_label} · {ch_code}] [SKIP] No cached run yet in SQLite.",
                    extra={
                        "child_run_id": None,
                        "model_key": model_key,
                        "challenge_id": ch_id,
                        "status": "untested",
                        "failure_mode": "NONE",
                        "completed_pairs": progress["completed_pairs"],
                        "passed_pairs": progress["passed_pairs"],
                        "total_pairs": total,
                    },
                )
                continue

            last_child = replay_id
            progress = store.record_batch_child(
                batch_id, replay_id, passed=(cached["status"] == "passed")
            )
            _record_batch_event(
                batch_id,
                batch_seq,
                event_type="pair_done",
                phase="completed",
                message=(
                    f"[{short_label} · {ch_code}] [CACHED REPLAY] "
                    f"{cached['status'].upper()} ({cached['failure_mode']}) · 0 API tokens spent."
                ),
                extra={
                    "child_run_id": replay_id,
                    "model_key": model_key,
                    "challenge_id": ch_id,
                    "status": cached["status"],
                    "failure_mode": cached["failure_mode"],
                    "completed_pairs": progress["completed_pairs"],
                    "passed_pairs": progress["passed_pairs"],
                    "total_pairs": total,
                },
            )
            await asyncio.sleep(0.06)

        batch = store.update_batch(batch_id, status="complete", finished_at=utc_now()) or {}
        passed = int(batch.get("passed_pairs", 0))
        completed = int(batch.get("completed_pairs", total))
        _record_batch_event(
            batch_id,
            batch_seq,
            event_type="done",
            phase="completed",
            message=f"[CACHED REPLAY] Complete: {passed}/{completed} passed · 0 API tokens spent.",
            extra={
                "status": "passed" if passed == total else "failed",
                "passed_pairs": passed,
                "completed_pairs": completed,
                "total_pairs": total,
                "last_run_id": last_child,
            },
        )

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "sandbox_mode": sandbox_mode(),
            "rate_limit": {"max_live_runs": rl_max, "window_seconds": rl_window},
            "max_concurrency": MAX_LIVE_CONCURRENCY,
        }

    @app.get("/api/challenges")
    async def api_challenges() -> dict[str, Any]:
        return {"challenges": list_challenges()}

    @app.get("/api/overview")
    async def api_overview() -> dict[str, Any]:
        models = list_models()
        challenges = list_challenges()
        return {
            "models": models,
            "challenges": challenges,
            "leaderboard": store.get_leaderboard(models, challenges),
            "heatmap": store.get_heatmap(models, challenges),
            "recent_runs": store.list_recent_runs(16),
            "limits": {
                "rate_limit_max": rl_max,
                "rate_limit_window_seconds": rl_window,
                "max_concurrency": MAX_LIVE_CONCURRENCY,
                "sandbox_timeout_seconds": 15,
            },
        }

    @app.get("/api/runs/{run_id}")
    async def api_get_run(run_id: str) -> dict[str, Any]:
        run = store.get_run(run_id) or store.get_batch(run_id)
        if not run:
            raise HTTPException(status_code=404, detail="Run not found.")
        return run

    @app.post("/api/runs", status_code=202)
    async def api_start_run(req: RunRequest, request: Request) -> JSONResponse:
        model_keys = list(dict.fromkeys(req.model_keys or ([req.model_key] if req.model_key else [])))
        challenge_ids = list(
            dict.fromkeys(req.challenge_ids or ([req.challenge_id] if req.challenge_id else []))
        )
        if not 1 <= len(model_keys) <= 2:
            return JSONResponse(status_code=400, content={"error": "Select 1 or 2 models."})
        if not 1 <= len(challenge_ids) <= 12:
            return JSONResponse(status_code=400, content={"error": "Select between 1 and 12 challenges."})

        model_cfgs = []
        for mk in model_keys:
            cfg = get_model_config(mk)
            if cfg is None:
                return JSONResponse(status_code=400, content={"error": f"Unsupported model: {mk}"})
            model_cfgs.append(cfg)

        challenge_dirs: list[Path] = []
        for cid in challenge_ids:
            ch_dir = get_challenge_dir(cid)
            if ch_dir is None:
                return JSONResponse(status_code=400, content={"error": f"Invalid challenge: {cid}"})
            challenge_dirs.append(ch_dir)

        pairs = [(cfg, ch_dir) for cfg in model_cfgs for ch_dir in challenge_dirs]
        is_batch = len(pairs) > 1

        if req.mode == "replay":
            if not is_batch:
                cfg, ch_dir = pairs[0]
                cached = store.get_latest_cached_run(cfg.key, ch_dir.name)
                if cached is None:
                    return JSONResponse(
                        status_code=404,
                        content={
                            "error": (
                                f"No cached run recorded yet for {cfg.short_label} on "
                                f"{ch_dir.name}. Click 'Run Live in Sandbox' once to cache it."
                            )
                        },
                    )
                replay_id = uuid.uuid4().hex[:12]
                initial_event = {
                    "seq": 1,
                    "type": "log",
                    "phase": "replay_start",
                    "message": f"Replaying cached run {cached['id']} from SQLite (zero API cost)…",
                    "timestamp": utc_now(),
                }
                store.create_run(
                    {
                        "id": replay_id,
                        "mode": "replay",
                        "model_key": cached["model_key"],
                        "model_name": cached["model_name"],
                        "challenge_id": cached["challenge_id"],
                        "status": cached["status"],
                        "failure_mode": cached["failure_mode"],
                        "latency_ms": cached["latency_ms"],
                        "test_time_ms": cached["test_time_ms"],
                        "prompt_tokens": cached["prompt_tokens"],
                        "completion_tokens": cached["completion_tokens"],
                        "total_tokens": cached["total_tokens"],
                        "lines_changed": cached["lines_changed"],
                        "before_code": cached["before_code"],
                        "after_code": cached["after_code"],
                        "unified_diff": cached["unified_diff"],
                        "pytest_output": cached["pytest_output"],
                        "error_message": cached["error_message"],
                        "events": [initial_event],
                        "created_at": utc_now(),
                        "finished_at": utc_now(),
                    }
                )
                task = asyncio.create_task(_execute_replay_run(replay_id, cached))
                app.state.tasks.add(task)
                task.add_done_callback(app.state.tasks.discard)
                return JSONResponse(
                    status_code=202,
                    content={
                        "id": replay_id,
                        "mode": "replay",
                        "source_run_id": cached["id"],
                        "is_batch": False,
                        "total_pairs": 1,
                    },
                )

            replay_items: list[tuple[str, str, str, dict[str, Any] | None]] = []
            found_any = False
            for cfg, ch_dir in pairs:
                cached = store.get_latest_cached_run(cfg.key, ch_dir.name)
                if cached is not None:
                    found_any = True
                    replay_id = uuid.uuid4().hex[:12]
                    store.create_run(
                        {
                            "id": replay_id,
                            "mode": "replay",
                            "model_key": cached["model_key"],
                            "model_name": cached["model_name"],
                            "challenge_id": cached["challenge_id"],
                            "status": cached["status"],
                            "failure_mode": cached["failure_mode"],
                            "latency_ms": cached["latency_ms"],
                            "test_time_ms": cached["test_time_ms"],
                            "prompt_tokens": cached["prompt_tokens"],
                            "completion_tokens": cached["completion_tokens"],
                            "total_tokens": cached["total_tokens"],
                            "lines_changed": cached["lines_changed"],
                            "before_code": cached["before_code"],
                            "after_code": cached["after_code"],
                            "unified_diff": cached["unified_diff"],
                            "pytest_output": cached["pytest_output"],
                            "error_message": cached["error_message"],
                            "events": [],
                            "created_at": utc_now(),
                            "finished_at": utc_now(),
                        }
                    )
                    replay_items.append((replay_id, cfg.key, ch_dir.name, cached))
                else:
                    replay_items.append(("", cfg.key, ch_dir.name, None))

            if not found_any:
                return JSONResponse(
                    status_code=404,
                    content={
                        "error": (
                            "No cached runs exist yet for the selected models and challenges. "
                            "Click 'Run Live in Sandbox' first."
                        )
                    },
                )

            batch_id = uuid.uuid4().hex[:12]
            init_ev = {
                "seq": 1,
                "type": "log",
                "phase": "replay_start",
                "message": f"Replaying {len(pairs)} selected evaluations from SQLite (zero API cost)…",
                "timestamp": utc_now(),
            }
            store.create_batch(
                {
                    "id": batch_id,
                    "mode": "replay",
                    "status": "running",
                    "model_keys": model_keys,
                    "challenge_ids": challenge_ids,
                    "total_pairs": len(pairs),
                    "events": [init_ev],
                }
            )
            task = asyncio.create_task(_execute_replay_batch(batch_id, replay_items, [1]))
            app.state.tasks.add(task)
            task.add_done_callback(app.state.tasks.discard)
            return JSONResponse(
                status_code=202,
                content={
                    "id": batch_id,
                    "mode": "replay",
                    "is_batch": True,
                    "total_pairs": len(pairs),
                },
            )

        missing_keys = [cfg.short_label for cfg in model_cfgs if not cfg.configured]
        if missing_keys:
            return JSONResponse(
                status_code=503,
                content={
                    "error": (
                        f"{', '.join(missing_keys)} missing server API key(s). "
                        "Use 'Instant Cached Replay' if cached runs exist, or configure .env."
                    )
                },
            )

        client_ip = extract_client_ip(request)
        allowed, retry_after = rate_limiter.check_and_consume(client_ip)
        if not allowed:
            return JSONResponse(
                status_code=429,
                headers={"Retry-After": str(retry_after)},
                content={
                    "error": (
                        f"Rate limit exceeded: max {rl_max} live runs per {rl_window // 60} minutes "
                        f"per IP. Try again in {retry_after}s or use Instant Cached Replay."
                    ),
                    "retry_after_s": retry_after,
                },
            )

        if not is_batch:
            cfg, ch_dir = pairs[0]
            before_code = (ch_dir / "buggy.py").read_text(encoding="utf-8")
            run_id = uuid.uuid4().hex[:12]
            initial_event = {
                "seq": 1,
                "type": "log",
                "phase": "accepted",
                "message": f"Accepted live run {run_id} for {cfg.short_label} on {ch_dir.name}.",
                "timestamp": utc_now(),
            }
            store.create_run(
                {
                    "id": run_id,
                    "mode": "live",
                    "model_key": cfg.key,
                    "model_name": cfg.model_name,
                    "challenge_id": ch_dir.name,
                    "status": "queued",
                    "failure_mode": "NONE",
                    "before_code": before_code,
                    "events": [initial_event],
                    "created_at": utc_now(),
                }
            )
            task = asyncio.create_task(_execute_live_run(run_id, cfg.key, ch_dir, before_code))
            app.state.tasks.add(task)
            task.add_done_callback(app.state.tasks.discard)
            return JSONResponse(
                status_code=202,
                content={"id": run_id, "mode": "live", "is_batch": False, "total_pairs": 1},
            )

        batch_id = uuid.uuid4().hex[:12]
        batch_items: list[tuple[str, str, Path, str]] = []
        for cfg, ch_dir in pairs:
            before_code = (ch_dir / "buggy.py").read_text(encoding="utf-8")
            run_id = uuid.uuid4().hex[:12]
            store.create_run(
                {
                    "id": run_id,
                    "mode": "live",
                    "model_key": cfg.key,
                    "model_name": cfg.model_name,
                    "challenge_id": ch_dir.name,
                    "status": "queued",
                    "failure_mode": "NONE",
                    "before_code": before_code,
                    "events": [
                        {
                            "seq": 1,
                            "type": "log",
                            "phase": "accepted",
                            "message": f"Queued in suite {batch_id} for {cfg.short_label} on {ch_dir.name}.",
                            "timestamp": utc_now(),
                        }
                    ],
                    "created_at": utc_now(),
                }
            )
            batch_items.append((run_id, cfg.key, ch_dir, before_code))

        init_ev = {
            "seq": 1,
            "type": "log",
            "phase": "accepted",
            "message": (
                f"Started suite {batch_id}: {len(model_keys)} model(s) × {len(challenge_ids)} challenge(s) "
                f"= {len(pairs)} runs (max {MAX_LIVE_CONCURRENCY} concurrent sandboxes)."
            ),
            "timestamp": utc_now(),
        }
        store.create_batch(
            {
                "id": batch_id,
                "mode": "live",
                "status": "running",
                "model_keys": model_keys,
                "challenge_ids": challenge_ids,
                "total_pairs": len(pairs),
                "events": [init_ev],
            }
        )
        task = asyncio.create_task(_execute_live_batch(batch_id, batch_items, [1]))
        app.state.tasks.add(task)
        task.add_done_callback(app.state.tasks.discard)
        return JSONResponse(
            status_code=202,
            content={"id": batch_id, "mode": "live", "is_batch": True, "total_pairs": len(pairs)},
        )

    @app.get("/api/runs/{run_id}/events")
    async def api_run_events(run_id: str) -> StreamingResponse:
        run = store.get_run(run_id) or store.get_batch(run_id)
        if not run:
            raise HTTPException(status_code=404, detail="Run not found.")

        is_batch = bool(run.get("is_batch"))
        queue = bus.subscribe(run_id)

        async def event_stream():
            sent_seqs: set[int] = set()
            done_sent = False
            try:
                latest = (store.get_batch(run_id) if is_batch else store.get_run(run_id)) or run
                for ev in latest.get("events", []):
                    seq = int(ev.get("seq", 0))
                    if seq in sent_seqs:
                        continue
                    sent_seqs.add(seq)
                    yield _format_sse(ev.get("type", "log"), ev)
                    if ev.get("type") == "done":
                        done_sent = True

                # Only exit immediately if a live run already reached terminal state
                # and recorded its final done event (replays always stream through the task).
                if done_sent:
                    return

                while True:
                    try:
                        ev = await asyncio.wait_for(queue.get(), timeout=15.0)
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    seq = int(ev.get("seq", 0))
                    if seq in sent_seqs:
                        continue
                    sent_seqs.add(seq)
                    yield _format_sse(ev.get("type", "log"), ev)
                    if ev.get("type") == "done":
                        return
            finally:
                bus.unsubscribe(run_id, queue)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/", response_class=HTMLResponse)
    async def serve_index() -> FileResponse:
        return FileResponse(WEB_ROOT / "index.html")

    @app.get("/execution.html")
    @app.get("/results.html")
    async def legacy_redirects() -> RedirectResponse:
        return RedirectResponse(url="/", status_code=302)

    app.mount("/static", StaticFiles(directory=str(WEB_ROOT / "static")), name="static")
    return app


# Delay default app creation only after static directory exists or ensure it exists cleanly.
(WEB_ROOT / "static").mkdir(parents=True, exist_ok=True)
app = create_app()


def main() -> None:
    import argparse
    import uvicorn

    parser = argparse.ArgumentParser(description="Run the public CodeDebugArena benchmark server.")
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    args = parser.parse_args()
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()

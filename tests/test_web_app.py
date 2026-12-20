"""Tests for the public zero-login CodeDebugArena FastAPI backend and sandbox."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from web import models, sandbox, server  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent


def _fake_client_factory(code_to_return: str, *, delay_s: float = 0.0, active_tracker: dict | None = None):
    class _FakeCompletions:
        async def create(self, **kwargs):
            if active_tracker is not None:
                active_tracker["current"] += 1
                active_tracker["max"] = max(active_tracker["max"], active_tracker["current"])
            try:
                if delay_s:
                    await asyncio.sleep(delay_s)
                if active_tracker is not None:
                    active_tracker["calls"].append(kwargs)
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(content=f"```python\n{code_to_return.rstrip()}\n```")
                        )
                    ],
                    usage=SimpleNamespace(prompt_tokens=120, completion_tokens=45, total_tokens=165),
                )
            finally:
                if active_tracker is not None:
                    active_tracker["current"] -= 1

    class _FakeClient:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=_FakeCompletions())

        async def close(self):
            return None

    return _FakeClient


def test_no_auth_files_or_login_gates_remain():
    assert not (REPO_ROOT / "web" / "auth.js").exists()
    index_html = (REPO_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    assert "auth.js" not in index_html
    assert "CDA_ACCESS_TOKEN" not in index_html
    assert "Blind-Test Verified (Hidden pytest)" in index_html


def test_default_model_registry_and_env_overrides(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "gem-secret-123")
    monkeypatch.setenv("GROQ_API_KEY", "groq-secret-456")
    monkeypatch.delenv("GEMINI_DEMO_MODEL", raising=False)
    monkeypatch.delenv("GROQ_DEMO_MODEL", raising=False)

    items = {m["key"]: m for m in models.list_models()}
    assert items["gemini"]["model_name"] == "gemini-3.8-flash"
    assert items["gemini"]["base_url"] == "https://generativelanguage.googleapis.com/v1beta/openai/"
    assert items["gemini"]["configured"] is True
    assert items["groq"]["model_name"] == "openai/gpt-oss-120b"
    assert items["groq"]["base_url"] == "https://api.groq.com/openai/v1"
    assert items["groq"]["configured"] is True
    assert "gem-secret-123" not in json.dumps(items)
    assert "groq-secret-456" not in json.dumps(items)

    monkeypatch.setenv("GEMINI_DEMO_MODEL", "gemini-custom-test")
    assert models.get_model_config("gemini").model_name == "gemini-custom-test"


def test_blind_prompt_never_includes_tests_or_readme():
    ch_dir = REPO_ROOT / "challenges" / "01_binary_search_off_by_one"
    buggy_code = (ch_dir / "buggy.py").read_text(encoding="utf-8")
    test_code = (ch_dir / "test_challenge.py").read_text(encoding="utf-8")
    readme_text = (ch_dir / "README.md").read_text(encoding="utf-8")

    messages = models.build_blind_prompt("01_binary_search_off_by_one", buggy_code)
    joined = "\n".join(m["content"] for m in messages)

    assert "def binary_search" in joined
    assert "test_find_second_element" not in joined
    assert "test_challenge.py" not in joined
    assert test_code[:60] not in joined
    assert "Initialize `right = len(arr) - 1`" not in joined
    assert readme_text[:60] not in joined


def test_hardened_docker_command_and_failure_classification():
    cmd = sandbox.build_docker_command("cda-sbx-abc", "/tmp/cda_runs/run_abc")
    joined = " ".join(cmd)
    for required in (
        "--user 10001:10001",
        "--read-only",
        "--network=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--cpus=0.5",
        "--memory=256m",
        "--pids-limit=64",
        "--tmpfs /tmp:rw,noexec,nosuid,size=32m",
        "/tmp/cda_runs/run_abc:/work:ro",
        "CHALLENGE_TARGET=buggy",
        "-p no:cacheprovider",
    ):
        assert required in joined
    assert sandbox.SANDBOX_TIMEOUT_SECONDS == 15

    assert sandbox.classify_failure_mode(status="passed") == "PASS"
    assert sandbox.classify_failure_mode(status="timeout", timed_out=True) == "TIMEOUT_15S"
    assert (
        sandbox.classify_failure_mode(
            status="failed", lines_changed=2, syntax_error="SyntaxError on line 1"
        )
        == "SYNTAX_ERROR"
    )
    assert sandbox.classify_failure_mode(status="failed", lines_changed=0) == "NO_CHANGE"
    assert (
        sandbox.classify_failure_mode(
            status="failed",
            lines_changed=3,
            pytest_output="FAILED test_challenge.py::test_x - AssertionError",
        )
        == "ASSERTION_FAILURE"
    )


def test_public_endpoints_live_run_sse_sqlite_and_replay(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-gem-key")
    monkeypatch.setenv("CDA_SANDBOX_MODE", "local")
    monkeypatch.setenv("CDA_RUNS_DIR", str(tmp_path / "runs"))

    fixed_code = (REPO_ROOT / "challenges" / "01_binary_search_off_by_one" / "fixed.py").read_text(
        encoding="utf-8"
    )
    tracker = {"current": 0, "max": 0, "calls": []}
    app = server.create_app(
        db_path=tmp_path / "arena.db",
        client_factory=_fake_client_factory(fixed_code, active_tracker=tracker),
    )

    with TestClient(app) as client:
        assert client.get("/").status_code == 200
        assert client.get("/health").status_code == 200

        overview = client.get("/api/overview").json()
        assert len(overview["challenges"]) == 12
        assert len(overview["models"]) == 2

        # Replay before any cached run returns 404 cleanly.
        no_cache = client.post(
            "/api/runs",
            json={
                "model_key": "gemini",
                "challenge_id": "01_binary_search_off_by_one",
                "mode": "replay",
            },
        )
        assert no_cache.status_code == 404

        # Live run executes blind model + hidden pytest, streams SSE, and persists to SQLite.
        live_res = client.post(
            "/api/runs",
            json={
                "model_key": "gemini",
                "challenge_id": "01_binary_search_off_by_one",
                "mode": "live",
            },
        )
        assert live_res.status_code == 202
        run_id = live_res.json()["id"]

        with client.stream("GET", f"/api/runs/{run_id}/events") as stream:
            body = "".join(stream.iter_text())
        assert "event: done" in body
        assert "PASS" in body

        run_detail = client.get(f"/api/runs/{run_id}").json()
        assert run_detail["status"] == "passed"
        assert run_detail["failure_mode"] == "PASS"
        assert run_detail["total_tokens"] == 165
        assert run_detail["lines_changed"] > 0
        assert "--- a/buggy.py" in run_detail["unified_diff"]
        assert "test_find_second_element" not in str(tracker["calls"])

        # Leaderboard & heatmap reflect the single live run.
        after_overview = client.get("/api/overview").json()
        gem_row = next(r for r in after_overview["leaderboard"] if r["model_key"] == "gemini")
        assert gem_row["pass_at_1"] == 100.0
        assert gem_row["passed_challenges"] == 1
        assert gem_row["total_runs"] == 1
        assert gem_row["avg_tokens"] == 165

        # Instant Cached Replay spends 0 LLM calls and does not skew live run counts.
        calls_before_replay = len(tracker["calls"])
        replay_res = client.post(
            "/api/runs",
            json={
                "model_key": "gemini",
                "challenge_id": "01_binary_search_off_by_one",
                "mode": "replay",
            },
        )
        assert replay_res.status_code == 202
        replay_id = replay_res.json()["id"]
        with client.stream("GET", f"/api/runs/{replay_id}/events") as replay_stream:
            replay_body = "".join(replay_stream.iter_text())
        assert "[CACHED REPLAY]" in replay_body
        assert "event: done" in replay_body
        assert len(tracker["calls"]) == calls_before_replay

        final_overview = client.get("/api/overview").json()
        gem_row_after = next(r for r in final_overview["leaderboard"] if r["model_key"] == "gemini")
        assert gem_row_after["total_runs"] == 1


def test_rate_limit_3_per_10m_and_replay_exempt(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-gem-key")
    monkeypatch.setenv("CDA_SANDBOX_MODE", "local")
    monkeypatch.setenv("CDA_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("CDA_TRUST_PROXY", "1")

    fixed_code = (REPO_ROOT / "challenges" / "01_binary_search_off_by_one" / "fixed.py").read_text(
        encoding="utf-8"
    )
    app = server.create_app(
        db_path=tmp_path / "arena.db",
        client_factory=_fake_client_factory(fixed_code),
    )

    headers = {"X-Forwarded-For": "203.0.113.42"}
    with TestClient(app) as client:
        last_id = None
        for _ in range(3):
            res = client.post(
                "/api/runs",
                headers=headers,
                json={
                    "model_key": "gemini",
                    "challenge_id": "01_binary_search_off_by_one",
                    "mode": "live",
                },
            )
            assert res.status_code == 202
            last_id = res.json()["id"]
        with client.stream("GET", f"/api/runs/{last_id}/events") as s:
            _ = "".join(s.iter_text())

        blocked = client.post(
            "/api/runs",
            headers=headers,
            json={
                "model_key": "gemini",
                "challenge_id": "01_binary_search_off_by_one",
                "mode": "live",
            },
        )
        assert blocked.status_code == 429
        assert "Retry-After" in blocked.headers

        # Different IP still works.
        other_ip = client.post(
            "/api/runs",
            headers={"X-Forwarded-For": "198.51.100.9"},
            json={
                "model_key": "gemini",
                "challenge_id": "01_binary_search_off_by_one",
                "mode": "live",
            },
        )
        assert other_ip.status_code == 202

        # Replay remains unthrottled for the rate-limited IP.
        replay = client.post(
            "/api/runs",
            headers=headers,
            json={
                "model_key": "gemini",
                "challenge_id": "01_binary_search_off_by_one",
                "mode": "replay",
            },
        )
        assert replay.status_code == 202


def test_live_concurrency_capped_at_2(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-gem-key")
    monkeypatch.setenv("CDA_SANDBOX_MODE", "local")
    monkeypatch.setenv("CDA_RUNS_DIR", str(tmp_path / "runs"))

    fixed_code = (REPO_ROOT / "challenges" / "01_binary_search_off_by_one" / "fixed.py").read_text(
        encoding="utf-8"
    )
    tracker = {"current": 0, "max": 0, "calls": []}
    app = server.create_app(
        db_path=tmp_path / "arena.db",
        client_factory=_fake_client_factory(fixed_code, delay_s=0.15, active_tracker=tracker),
        rate_limit_max=10,
    )

    with TestClient(app) as client:
        run_ids = []
        for idx in range(4):
            res = client.post(
                "/api/runs",
                headers={"X-Forwarded-For": f"198.51.100.{idx + 1}"},
                json={
                    "model_key": "gemini",
                    "challenge_id": "01_binary_search_off_by_one",
                    "mode": "live",
                },
            )
            assert res.status_code == 202
            run_ids.append(res.json()["id"])

        for run_id in run_ids:
            with client.stream("GET", f"/api/runs/{run_id}/events") as stream:
                _ = "".join(stream.iter_text())

    assert tracker["max"] <= 2
    assert len(tracker["calls"]) == 4


def test_multi_model_multi_challenge_batch_live_and_replay(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-gem-key")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    monkeypatch.setenv("CDA_SANDBOX_MODE", "local")
    monkeypatch.setenv("CDA_RUNS_DIR", str(tmp_path / "runs"))

    c1_fixed = (REPO_ROOT / "challenges" / "01_binary_search_off_by_one" / "fixed.py").read_text(
        encoding="utf-8"
    )
    c2_fixed = (REPO_ROOT / "challenges" / "02_mutable_default_trap" / "fixed.py").read_text(
        encoding="utf-8"
    )
    tracker = {"current": 0, "max": 0, "calls": 0}

    class _DispatchCompletions:
        async def create(self, **kwargs):
            tracker["current"] += 1
            tracker["max"] = max(tracker["max"], tracker["current"])
            try:
                await asyncio.sleep(0.05)
                tracker["calls"] += 1
                user_msg = kwargs["messages"][-1]["content"]
                code = c2_fixed if "02_mutable_default_trap" in user_msg else c1_fixed
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(content=f"```python\n{code.rstrip()}\n```")
                        )
                    ],
                    usage=SimpleNamespace(prompt_tokens=100, completion_tokens=50, total_tokens=150),
                )
            finally:
                tracker["current"] -= 1

    class _DispatchClient:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=_DispatchCompletions())

        async def close(self):
            return None

    app = server.create_app(db_path=tmp_path / "arena.db", client_factory=_DispatchClient)

    with TestClient(app) as client:
        res = client.post(
            "/api/runs",
            json={
                "model_keys": ["gemini", "groq"],
                "challenge_ids": [
                    "01_binary_search_off_by_one",
                    "02_mutable_default_trap",
                ],
                "mode": "live",
            },
        )
        assert res.status_code == 202
        payload = res.json()
        assert payload["is_batch"] is True
        assert payload["total_pairs"] == 4
        batch_id = payload["id"]

        with client.stream("GET", f"/api/runs/{batch_id}/events") as stream:
            sse_text = "".join(stream.iter_text())
        assert sse_text.count("event: pair_done") == 4
        assert "event: done" in sse_text
        assert "4/4 passed" in sse_text

        overview = client.get("/api/overview").json()
        for row in overview["leaderboard"]:
            assert row["passed_challenges"] == 2
            assert row["evaluated_challenges"] == 2
            assert row["pass_at_1"] == 100.0
            assert row["total_runs"] == 2

        calls_before_replay = tracker["calls"]
        replay_res = client.post(
            "/api/runs",
            json={
                "model_keys": ["gemini", "groq"],
                "challenge_ids": [
                    "01_binary_search_off_by_one",
                    "02_mutable_default_trap",
                ],
                "mode": "replay",
            },
        )
        assert replay_res.status_code == 202
        replay_id = replay_res.json()["id"]
        with client.stream("GET", f"/api/runs/{replay_id}/events") as replay_stream:
            replay_sse = "".join(replay_stream.iter_text())
        assert replay_sse.count("event: pair_done") == 4
        assert "[CACHED REPLAY]" in replay_sse
        assert tracker["calls"] == calls_before_replay

    assert tracker["max"] <= 2

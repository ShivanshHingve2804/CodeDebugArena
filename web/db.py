"""SQLite persistence, leaderboard aggregations, and cached replay storage."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

WEB_ROOT = Path(__file__).resolve().parent
TERMINAL_STATUSES = ("passed", "failed", "timeout", "agent_error")
_DB_LOCK = threading.RLock()


def default_db_path() -> Path:
    configured = os.environ.get("CDA_DB_PATH", "").strip()
    if configured:
        return Path(configured)
    return WEB_ROOT / "arena.db"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ArenaStore:
    """Thread-safe SQLite repository for benchmark runs and cached replays."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path) if db_path else default_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with _DB_LOCK:
            with self._connect() as conn:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS runs (
                        id TEXT PRIMARY KEY,
                        mode TEXT NOT NULL,
                        model_key TEXT NOT NULL,
                        model_name TEXT NOT NULL,
                        challenge_id TEXT NOT NULL,
                        status TEXT NOT NULL,
                        failure_mode TEXT NOT NULL DEFAULT 'NONE',
                        latency_ms INTEGER NOT NULL DEFAULT 0,
                        test_time_ms INTEGER NOT NULL DEFAULT 0,
                        prompt_tokens INTEGER NOT NULL DEFAULT 0,
                        completion_tokens INTEGER NOT NULL DEFAULT 0,
                        total_tokens INTEGER NOT NULL DEFAULT 0,
                        lines_changed INTEGER NOT NULL DEFAULT 0,
                        before_code TEXT NOT NULL DEFAULT '',
                        after_code TEXT NOT NULL DEFAULT '',
                        unified_diff TEXT NOT NULL DEFAULT '',
                        pytest_output TEXT NOT NULL DEFAULT '',
                        error_message TEXT NOT NULL DEFAULT '',
                        events_json TEXT NOT NULL DEFAULT '[]',
                        created_at TEXT NOT NULL,
                        finished_at TEXT
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_runs_model_challenge_created
                    ON runs (model_key, challenge_id, created_at DESC);
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS batches (
                        id TEXT PRIMARY KEY,
                        mode TEXT NOT NULL,
                        status TEXT NOT NULL,
                        model_keys_json TEXT NOT NULL,
                        challenge_ids_json TEXT NOT NULL,
                        child_run_ids_json TEXT NOT NULL DEFAULT '[]',
                        total_pairs INTEGER NOT NULL DEFAULT 0,
                        completed_pairs INTEGER NOT NULL DEFAULT 0,
                        passed_pairs INTEGER NOT NULL DEFAULT 0,
                        events_json TEXT NOT NULL DEFAULT '[]',
                        created_at TEXT NOT NULL,
                        finished_at TEXT
                    );
                    """
                )
                conn.commit()

    def _row_to_dict(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        try:
            data["events"] = json.loads(data.pop("events_json", "[]") or "[]")
        except json.JSONDecodeError:
            data["events"] = []
        return data

    def create_run(self, payload: dict[str, Any]) -> dict[str, Any]:
        record = {
            "id": payload["id"],
            "mode": payload.get("mode", "live"),
            "model_key": payload["model_key"],
            "model_name": payload["model_name"],
            "challenge_id": payload["challenge_id"],
            "status": payload.get("status", "queued"),
            "failure_mode": payload.get("failure_mode", "NONE"),
            "latency_ms": int(payload.get("latency_ms", 0)),
            "test_time_ms": int(payload.get("test_time_ms", 0)),
            "prompt_tokens": int(payload.get("prompt_tokens", 0)),
            "completion_tokens": int(payload.get("completion_tokens", 0)),
            "total_tokens": int(payload.get("total_tokens", 0)),
            "lines_changed": int(payload.get("lines_changed", 0)),
            "before_code": payload.get("before_code", ""),
            "after_code": payload.get("after_code", ""),
            "unified_diff": payload.get("unified_diff", ""),
            "pytest_output": payload.get("pytest_output", ""),
            "error_message": payload.get("error_message", ""),
            "events_json": json.dumps(payload.get("events", []), ensure_ascii=False),
            "created_at": payload.get("created_at") or utc_now(),
            "finished_at": payload.get("finished_at"),
        }
        with _DB_LOCK:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO runs (
                        id, mode, model_key, model_name, challenge_id, status, failure_mode,
                        latency_ms, test_time_ms, prompt_tokens, completion_tokens, total_tokens,
                        lines_changed, before_code, after_code, unified_diff, pytest_output,
                        error_message, events_json, created_at, finished_at
                    ) VALUES (
                        :id, :mode, :model_key, :model_name, :challenge_id, :status, :failure_mode,
                        :latency_ms, :test_time_ms, :prompt_tokens, :completion_tokens, :total_tokens,
                        :lines_changed, :before_code, :after_code, :unified_diff, :pytest_output,
                        :error_message, :events_json, :created_at, :finished_at
                    );
                    """,
                    record,
                )
                conn.commit()
        return self.get_run(record["id"]) or {}

    def update_run(self, run_id: str, **fields: Any) -> dict[str, Any] | None:
        if not fields:
            return self.get_run(run_id)
        allowed = {
            "mode", "model_name", "status", "failure_mode", "latency_ms", "test_time_ms",
            "prompt_tokens", "completion_tokens", "total_tokens", "lines_changed",
            "before_code", "after_code", "unified_diff", "pytest_output",
            "error_message", "finished_at",
        }
        updates: dict[str, Any] = {}
        for key, value in fields.items():
            if key == "events":
                updates["events_json"] = json.dumps(value, ensure_ascii=False)
            elif key in allowed:
                updates[key] = value
        if not updates:
            return self.get_run(run_id)
        assignments = ", ".join(f"{col} = :{col}" for col in updates)
        updates["run_id"] = run_id
        with _DB_LOCK:
            with self._connect() as conn:
                conn.execute(f"UPDATE runs SET {assignments} WHERE id = :run_id;", updates)
                conn.commit()
        return self.get_run(run_id)

    def append_event(self, run_id: str, event: dict[str, Any]) -> None:
        with _DB_LOCK:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT events_json FROM runs WHERE id = ?;", (run_id,)
                ).fetchone()
                if row is None:
                    return
                try:
                    events = json.loads(row["events_json"] or "[]")
                except json.JSONDecodeError:
                    events = []
                events.append(event)
                conn.execute(
                    "UPDATE runs SET events_json = ? WHERE id = ?;",
                    (json.dumps(events, ensure_ascii=False), run_id),
                )
                conn.commit()

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with _DB_LOCK:
            with self._connect() as conn:
                row = conn.execute("SELECT * FROM runs WHERE id = ?;", (run_id,)).fetchone()
        return self._row_to_dict(row)

    def get_latest_cached_run(self, model_key: str, challenge_id: str) -> dict[str, Any] | None:
        """Fetch the latest completed live run for (model_key, challenge_id)."""
        placeholders = ",".join("?" for _ in TERMINAL_STATUSES)
        with _DB_LOCK:
            with self._connect() as conn:
                row = conn.execute(
                    f"""
                    SELECT * FROM runs
                    WHERE model_key = ? AND challenge_id = ?
                      AND mode = 'live' AND status IN ({placeholders})
                    ORDER BY created_at DESC, rowid DESC
                    LIMIT 1;
                    """,
                    (model_key, challenge_id, *TERMINAL_STATUSES),
                ).fetchone()
        return self._row_to_dict(row)

    def get_latest_live_matrix(self) -> dict[tuple[str, str], dict[str, Any]]:
        """Return the latest completed live run keyed by (model_key, challenge_id)."""
        placeholders = ",".join("?" for _ in TERMINAL_STATUSES)
        with _DB_LOCK:
            with self._connect() as conn:
                rows = conn.execute(
                    f"""
                    SELECT * FROM runs
                    WHERE mode = 'live' AND status IN ({placeholders})
                    ORDER BY created_at DESC, rowid DESC;
                    """,
                    TERMINAL_STATUSES,
                ).fetchall()
        latest: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            key = (row["model_key"], row["challenge_id"])
            if key not in latest:
                item = self._row_to_dict(row)
                if item is not None:
                    latest[key] = item
        return latest

    def get_leaderboard(
        self,
        models: list[dict[str, Any]],
        challenges: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Aggregate Pass@1, avg latency, and avg tokens across live runs."""
        latest_matrix = self.get_latest_live_matrix()
        placeholders = ",".join("?" for _ in TERMINAL_STATUSES)
        with _DB_LOCK:
            with self._connect() as conn:
                agg_rows = conn.execute(
                    f"""
                    SELECT
                        model_key,
                        COUNT(*) AS total_runs,
                        AVG(latency_ms) AS avg_latency_ms,
                        AVG(total_tokens) AS avg_tokens
                    FROM runs
                    WHERE mode = 'live' AND status IN ({placeholders})
                    GROUP BY model_key;
                    """,
                    TERMINAL_STATUSES,
                ).fetchall()
        agg_by_model = {row["model_key"]: dict(row) for row in agg_rows}

        board: list[dict[str, Any]] = []
        total_challenges = len(challenges)
        for model in models:
            key = model["key"]
            evaluated = [
                latest_matrix[(key, ch["id"])]
                for ch in challenges
                if (key, ch["id"]) in latest_matrix
            ]
            passed = sum(1 for item in evaluated if item["status"] == "passed")
            evaluated_count = len(evaluated)
            pass_at_1 = round((passed / evaluated_count) * 100, 1) if evaluated_count else 0.0
            agg = agg_by_model.get(key, {})
            board.append(
                {
                    "model_key": key,
                    "short_label": model["short_label"],
                    "label": model["label"],
                    "provider": model["provider"],
                    "model_name": model["model_name"],
                    "configured": model["configured"],
                    "pass_at_1": pass_at_1,
                    "passed_challenges": passed,
                    "evaluated_challenges": evaluated_count,
                    "total_challenges": total_challenges,
                    "total_runs": int(agg.get("total_runs") or 0),
                    "avg_latency_ms": round(float(agg.get("avg_latency_ms") or 0.0)),
                    "avg_tokens": round(float(agg.get("avg_tokens") or 0.0)),
                }
            )
        board.sort(
            key=lambda row: (
                -row["pass_at_1"],
                -row["passed_challenges"],
                row["avg_latency_ms"] if row["evaluated_challenges"] else 10**9,
            )
        )
        return board

    def get_heatmap(
        self,
        models: list[dict[str, Any]],
        challenges: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Build the 2 x 12 Pass/Fail heatmap payload."""
        latest_matrix = self.get_latest_live_matrix()
        rows: list[dict[str, Any]] = []
        for model in models:
            cells: list[dict[str, Any]] = []
            for challenge in challenges:
                hit = latest_matrix.get((model["key"], challenge["id"]))
                cells.append(
                    {
                        "challenge_id": challenge["id"],
                        "code": challenge["code"],
                        "challenge_name": challenge["name"],
                        "status": hit["status"] if hit else "untested",
                        "failure_mode": hit["failure_mode"] if hit else "NONE",
                        "run_id": hit["id"] if hit else None,
                        "latency_ms": hit["latency_ms"] if hit else 0,
                        "total_tokens": hit["total_tokens"] if hit else 0,
                    }
                )
            rows.append(
                {
                    "model_key": model["key"],
                    "short_label": model["short_label"],
                    "model_name": model["model_name"],
                    "cells": cells,
                }
            )
        return rows

    def list_recent_runs(self, limit: int = 16) -> list[dict[str, Any]]:
        with _DB_LOCK:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT id, mode, model_key, model_name, challenge_id, status,
                           failure_mode, latency_ms, test_time_ms, total_tokens,
                           lines_changed, created_at, finished_at
                    FROM runs
                    ORDER BY created_at DESC, rowid DESC
                    LIMIT ?;
                    """,
                    (limit,),
                ).fetchall()
        return [dict(row) for row in rows]

    def _batch_to_dict(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        for src_key, dst_key in (
            ("model_keys_json", "model_keys"),
            ("challenge_ids_json", "challenge_ids"),
            ("child_run_ids_json", "child_run_ids"),
            ("events_json", "events"),
        ):
            try:
                data[dst_key] = json.loads(data.pop(src_key, "[]") or "[]")
            except json.JSONDecodeError:
                data[dst_key] = []
        data["is_batch"] = True
        return data

    def create_batch(self, payload: dict[str, Any]) -> dict[str, Any]:
        record = {
            "id": payload["id"],
            "mode": payload.get("mode", "live"),
            "status": payload.get("status", "running"),
            "model_keys_json": json.dumps(payload.get("model_keys", []), ensure_ascii=False),
            "challenge_ids_json": json.dumps(payload.get("challenge_ids", []), ensure_ascii=False),
            "child_run_ids_json": json.dumps(payload.get("child_run_ids", []), ensure_ascii=False),
            "total_pairs": int(payload.get("total_pairs", 0)),
            "completed_pairs": int(payload.get("completed_pairs", 0)),
            "passed_pairs": int(payload.get("passed_pairs", 0)),
            "events_json": json.dumps(payload.get("events", []), ensure_ascii=False),
            "created_at": payload.get("created_at") or utc_now(),
            "finished_at": payload.get("finished_at"),
        }
        with _DB_LOCK:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO batches (
                        id, mode, status, model_keys_json, challenge_ids_json,
                        child_run_ids_json, total_pairs, completed_pairs, passed_pairs,
                        events_json, created_at, finished_at
                    ) VALUES (
                        :id, :mode, :status, :model_keys_json, :challenge_ids_json,
                        :child_run_ids_json, :total_pairs, :completed_pairs, :passed_pairs,
                        :events_json, :created_at, :finished_at
                    );
                    """,
                    record,
                )
                conn.commit()
        return self.get_batch(record["id"]) or {}

    def get_batch(self, batch_id: str) -> dict[str, Any] | None:
        with _DB_LOCK:
            with self._connect() as conn:
                row = conn.execute("SELECT * FROM batches WHERE id = ?;", (batch_id,)).fetchone()
        return self._batch_to_dict(row)

    def append_batch_event(self, batch_id: str, event: dict[str, Any]) -> None:
        with _DB_LOCK:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT events_json FROM batches WHERE id = ?;", (batch_id,)
                ).fetchone()
                if row is None:
                    return
                try:
                    events = json.loads(row["events_json"] or "[]")
                except json.JSONDecodeError:
                    events = []
                events.append(event)
                conn.execute(
                    "UPDATE batches SET events_json = ? WHERE id = ?;",
                    (json.dumps(events, ensure_ascii=False), batch_id),
                )
                conn.commit()

    def record_batch_child(
        self, batch_id: str, child_run_id: str | None, *, passed: bool = False
    ) -> dict[str, Any]:
        with _DB_LOCK:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT child_run_ids_json, completed_pairs, passed_pairs FROM batches WHERE id = ?;",
                    (batch_id,),
                ).fetchone()
                if row is None:
                    return {"completed_pairs": 0, "passed_pairs": 0}
                try:
                    child_ids = json.loads(row["child_run_ids_json"] or "[]")
                except json.JSONDecodeError:
                    child_ids = []
                if child_run_id and child_run_id not in child_ids:
                    child_ids.append(child_run_id)
                completed = int(row["completed_pairs"] or 0) + 1
                passed_count = int(row["passed_pairs"] or 0) + (1 if passed else 0)
                conn.execute(
                    """
                    UPDATE batches
                    SET child_run_ids_json = ?, completed_pairs = ?, passed_pairs = ?
                    WHERE id = ?;
                    """,
                    (json.dumps(child_ids, ensure_ascii=False), completed, passed_count, batch_id),
                )
                conn.commit()
        return {"completed_pairs": completed, "passed_pairs": passed_count}

    def update_batch(self, batch_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {"status", "finished_at", "completed_pairs", "passed_pairs"}
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return self.get_batch(batch_id)
        assignments = ", ".join(f"{col} = :{col}" for col in updates)
        updates["batch_id"] = batch_id
        with _DB_LOCK:
            with self._connect() as conn:
                conn.execute(f"UPDATE batches SET {assignments} WHERE id = :batch_id;", updates)
                conn.commit()
        return self.get_batch(batch_id)

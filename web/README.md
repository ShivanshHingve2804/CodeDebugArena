# CodeDebugArena Public Web App

FastAPI + Server-Sent Events (SSE) dashboard backed by SQLite persistence, OpenAI-compatible free-tier model clients (`gemini-3.8-flash` & `openai/gpt-oss-120b`), and an isolated `--network=none` Docker sandbox.

## Architecture

- [`server.py`](server.py): Zero-login FastAPI API, sliding-window per-IP rate limiter (`3 live runs / 10 min`), `asyncio.Semaphore(2)` live concurrency cap, and `/api/runs/{id}/events` SSE stream.
- [`models.py`](models.py): Blind-test prompt builder (sends **only** `buggy.py`, never `test_challenge.py` or `README.md`) + `AsyncOpenAI` wrapper for Google AI Studio & Groq.
- [`sandbox.py`](sandbox.py): Hardened sibling Docker container evaluator (`--user 10001:10001`, `--read-only`, `--network=none`, `--cap-drop=ALL`, `--cpus=0.5`, `--memory=256m`, `--pids-limit=64`, 15s hard timeout), unified diff generator, and failure-mode classifier.
- [`db.py`](db.py): SQLite storage for live runs, `Pass@1` / latency / token leaderboard aggregations, `C1–C12` heatmap state, and zero-cost **Instant Cached Replay**.
- [`warm_cache.py`](warm_cache.py): Optional CLI helper (`python -m web.warm_cache`) to populate SQLite with real runs across all `2 × 12` cells.

## Local Run

```bash
python -m pip install -e ".[web,dev]"
export CDA_SANDBOX_MODE=local   # local dev only; Docker compose defaults to 'docker'
python web/server.py --host 127.0.0.1 --port 8000
```

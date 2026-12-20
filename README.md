# CodeDebugArena

> **Live Demo:** [Live Demo URL]

[![CI](https://github.com/ShivanshHingve2804/CodeDebugArena/actions/workflows/ci.yml/badge.svg)](https://github.com/ShivanshHingve2804/CodeDebugArena/actions/workflows/ci.yml)
![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)
![Challenges](https://img.shields.io/badge/challenges-12-orange.svg)
![License: MIT](https://img.shields.io/github/license/ShivanshHingve2804/CodeDebugArena)

**CodeDebugArena is a public, zero-login blind-test benchmark for evaluating AI coding agents on real Python debugging tasks inside a hardened Docker sandbox.** Visitors immediately see the model leaderboard, inspect unified diffs and hidden `pytest` diagnostics across all 12 challenges (`C1–C12`), stream live sandbox runs via SSE, or trigger zero-cost **Instant Cached Replays** from SQLite.

---

## Blind-Test & Hardened Sandbox Guarantees

1. **Strict Zero-Leak Blind Prompting**: The model receives **only `buggy.py`** (plus the challenge slug). Neither `test_challenge.py`, `fixed.py`, nor the challenge `README.md` root-cause writeup is ever sent to the model.
2. **Post-Generation Test Injection**: Only after the model returns a replacement `buggy.py` does the evaluator mount `test_challenge.py` read-only into an ephemeral test container.
3. **Hardened Container Execution** (`docker/Dockerfile.sandbox` + `web/sandbox.py`):
   - Non-root UID/GID: `--user 10001:10001`
   - Immutable root & workspace: `--read-only`, `-v /tmp/cda_runs/run_<id>:/work:ro`
   - Zero egress/ingress: `--network=none`
   - Privilege hardening: `--cap-drop=ALL`, `--security-opt=no-new-privileges:true`
   - Bounded compute: `--cpus=0.5`, `--memory=256m`, `--pids-limit=64`
   - Ephemeral scratch only: `--tmpfs /tmp:rw,noexec,nosuid,size=32m`
   - **15-second hard timeout** with automatic `docker rm -f` cleanup
4. **Public Abuse Controls**:
   - **No login / no visitor API-key wall**
   - Sliding-window per-IP rate limit: **3 live runs per 10 minutes** (cached replays are unlimited)
   - Global live execution cap: `asyncio.Semaphore(2)`

---

## Default Free Cloud Models (OpenAI-Compatible SDK)

| Slot | Model | Provider Tier | Env Model Var | API Key Env | Base URL |
|---|---|---|---|---|---|
| **1** | `gemini-3.8-flash` | Google AI Studio (Free) | `GEMINI_DEMO_MODEL` | `GEMINI_API_KEY` | `https://generativelanguage.googleapis.com/v1beta/openai/` |
| **2** | `openai/gpt-oss-120b` | Groq (Free) | `GROQ_DEMO_MODEL` | `GROQ_API_KEY` | `https://api.groq.com/openai/v1` |

All completed runs (patch diff, latency, token usage, hidden `pytest` output, failure-mode tag, and SSE step log) persist in SQLite (`CDA_DB_PATH`) so any visitor can click **Instant Cached Replay** with zero API cost.

---

## 3-Step Docker Quick Start

1. **Configure environment variables:**
   ```bash
   cp .env.example .env
   # Add your GEMINI_API_KEY and/or GROQ_API_KEY in .env (set SITE_ADDRESS=your-domain.com for Caddy TLS)
   ```

2. **Build the hardened sandbox image and start the public stack (`api` + `caddy`):**
   ```bash
   docker compose -f docker/docker-compose.public.yml --profile build build
   docker compose -f docker/docker-compose.public.yml up -d --build
   ```

3. **Open the benchmark:**
   Visit `http://localhost` (or `https://<SITE_ADDRESS>`).  
   *(Optional: pre-populate all 24 `model × challenge` cells in SQLite with real runs via `docker compose -f docker/docker-compose.public.yml exec api python -m web.warm_cache`.)*

---

## Local Development (Without Docker)

```bash
python -m pip install -e ".[web,dev]"

# For local development without Docker daemon (never use in production):
# PowerShell: $env:CDA_SANDBOX_MODE="local"
# Bash:       export CDA_SANDBOX_MODE=local
python web/server.py --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000`.

---

## Challenge Catalogue (C1–C12)

| # | Challenge | Area | Main Concept |
|---|---|---|---|
| 01 | Binary Search Off-by-One | Algorithms | Boundary conditions and loop invariants |
| 02 | Mutable Default Trap | Python semantics | Shared mutable defaults |
| 03 | Dict Mutation During Iteration | Data structures | Iterator invalidation |
| 04 | Floating Point Comparison | Numeric | IEEE 754 precision and tolerant comparison |
| 05 | Silent Exception Swallowing | Error handling | Catch expected exceptions without hiding defects |
| 06 | Thread-Unsafe Counter | Concurrency | Lost updates and synchronization |
| 07 | Closure Variable Capture | Python semantics | Late binding in closures |
| 08 | Unicode Normalization | Text processing | NFC/NFD equivalence |
| 09 | Recursive Fibonacci Blowup | Algorithms | Exponential complexity and memoization |
| 10 | File Handle Leak | Resource management | Context managers and exception paths |
| 11 | Incorrect Merge Sort | Algorithms | Merging both remaining subarrays |
| 12 | Cache Poisoning | State management | Mutable references and defensive copying |

Every challenge directory contains:

```text
challenges/XX_challenge_name/
├── buggy.py
├── fixed.py
├── test_challenge.py
└── README.md
```

---

## CLI Validator & Regression Tests

```bash
python runner.py list
python runner.py validate
python runner.py test --target fixed
python runner.py test --target buggy
python -m pytest tests/ -v --tb=short
```

GitHub Actions validates all 12 challenge suites and runner tests across Ubuntu, Windows, and macOS on Python 3.9–3.12.

## License

MIT. See [LICENSE](LICENSE).

## Author

**Shivansh Hingve** — [GitHub](https://github.com/ShivanshHingve2804)

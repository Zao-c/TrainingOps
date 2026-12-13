# Testing Guide

Tests follow a four-layer test pyramid so local iteration gets seconds-level feedback while CI enforces full regression coverage:

| Layer | Location | Scope & Dependencies | Recommended Command |
| --- | --- | --- | --- |
| **1. Fast Unit** | `tests/unit/` (32 files) | Pure in-memory logic (guardrails, routing, RAG, OCR, MCP, contracts) | `python -m pytest tests/unit -m "not integration" -q` |
| **2. SQLite & HTTP Integration** | `tests/sqlite_integration/` (151 files) | In-process SQLite DBs, auth/RBAC, booking concurrency, HTTP routes | `python -m pytest tests/sqlite_integration -m "not integration" -n auto --dist loadscope -q` |
| **3. PostgreSQL 16 Integration** | `tests/integration/` | Real PostgreSQL 16 service (`V2_PG_ITEST=1`) | `python -m pytest tests/integration -q` |
| **4. Browser E2E (3 roles)** | `web/e2e/` | Built frontend + Playwright Chromium | `npm --prefix web run test:e2e` |

## Notes

- `tests/conftest.py` fixes `V2_AUTH_MODE=demo` for the pytest process only; production runtime defaults to `real`.
- Parallel execution uses `pytest-xdist` with `--dist loadscope` so module-scoped fixtures are shared per worker without port or file collisions.
- On Windows hosts with system HTTP proxies configured, clear `HTTP_PROXY` / `HTTPS_PROXY` and set `NO_PROXY=127.0.0.1,localhost` when running loopback HTTP tests.

# V2-D05 / Agent B — backend image (python:3.12-slim).
# Build context = repository root. All paths below are relative to that root.
# No secret is baked into the image: DSNs, auth mode and the real-model
# credential file are injected at RUN time via environment / mounted files.
FROM node:24-bookworm-slim AS product-web
WORKDIR /build
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN npm run build

FROM python:3.12-slim

# Fail fast, no .pyc noise, unbuffered stdout so Docker/CI logs are real-time.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app

WORKDIR /app

# Only system libs needed by psycopg/argon2 wheels on slim; keep the layer small.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libpq5 ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

# Install pinned Python deps FIRST so the layer is cached on source-only edits.
# requirements.txt already pins alembic / psycopg / langgraph-checkpoint-postgres.
# Use the configurable pypi mirror when the build host needs one (no sudo).
ARG PIP_INDEX_URL=https://pypi.org/simple
COPY requirements.txt /app/requirements.txt
RUN pip install --index-url "$PIP_INDEX_URL" -r /app/requirements.txt \
    && python -m pip check

# Application code + everything the runtime and Alembic need.
# .dockerignore keeps secrets, .venv, reports, screenshots and caches OUT.
COPY src /app/src
COPY --from=product-web /build/dist /app/web/dist
COPY migrations /app/migrations
COPY alembic.ini /app/alembic.ini
COPY docs /app/docs
COPY scripts /app/scripts

# 启动期强依赖的静态资产：src/teaching/competition_inspector.py 在构造
# CompetitionInspector 时按 REPO_ROOT/assets/competition/scoring_rubric.json 读取
# 并校验细则，读不到直接抛 ContractError -> 进程起不来（干净容器 exit 1）。
# 必须显式 COPY：.dockerignore 只排除 assets/real、assets/source、assets/generated
# 与二进制后缀，competition/ 下的 JSON 不会被排除。COPY 位于下面的 chown 之前，
# 因此非特权用户 v2 可读。
COPY assets/competition/scoring_rubric.json /app/assets/competition/scoring_rubric.json

# Writable runtime state lives under /app/var (trace, sqlite fallbacks,
# checkpoint files). Owned by the unprivileged user, never root.
RUN mkdir -p /app/var /app/var/reports /app/var/teaching-library \
    && groupadd --system v2 && useradd --system --gid v2 --home-dir /app --no-create-home v2 \
    && chown -R v2:v2 /app

USER v2
EXPOSE 8765

# /api/health is served by the REAL ThreadingHTTPServer started by run_demo.py.
# The probe is the SAME ops module used by compose + CI: it GETs /api/health,
# parses JSON, and exits non-zero on any real failure. No embedded secrets.
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=5 \
  CMD python scripts/d05_deploy_log.py http://127.0.0.1:8765 || exit 1

# REAL entrypoint: scripts/run_demo.py -> V2Application + make_server().
# --host 0.0.0.0 is required inside a container; localhost would not be reachable.
# DB backend is chosen by V2_PG_*_DSN (else SQLite files under /app/var).
CMD ["python", "scripts/run_demo.py", "--host", "0.0.0.0", "--port", "8765", \
     "--db", "/app/var/v2.db", "--ckpt", "/app/var/v2-ckpt.db", \
     "--trace", "/app/var/v2-trace.jsonl"]

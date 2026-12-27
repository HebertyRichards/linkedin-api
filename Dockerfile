FROM ghcr.io/astral-sh/uv:0.14.0 AS uv

FROM python:3.13.18-slim AS builder

WORKDIR /app

COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1

# Exactly what uv.lock holds, hashes checked; it fails when the lock is behind pyproject.toml. No compiler
# needed: every dependency ships a manylinux wheel for cp313, and --no-build refuses to run a package's build.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-build --no-cache

FROM python:3.13.18-slim AS runner

WORKDIR /app

RUN addgroup --system appuser \
    && adduser --system --group appuser \
    && chown appuser:appuser /app

COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

COPY --chown=appuser:appuser . .

USER appuser

# A worker: no port, no HTTP server. Exec form, so SIGTERM reaches Python and the state is saved on stop.
CMD ["python", "-m", "app.main"]

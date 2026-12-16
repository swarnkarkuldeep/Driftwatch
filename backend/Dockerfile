# One image for every backend service (migrate, api, worker, fixture site).
# Build context is the repo root, because the fixture site lives beside backend/.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy

WORKDIR /app/backend
# Dependencies first, so editing code does not reinstall them.
COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY backend/ ./
COPY fixture_site/ /app/fixture_site/
RUN uv sync --frozen --no-dev

# The venv's python on PATH; /app on the path so `python -m fixture_site` works.
ENV PATH="/app/backend/.venv/bin:$PATH" PYTHONPATH="/app"
CMD ["python", "-m", "driftwatch", "worker"]

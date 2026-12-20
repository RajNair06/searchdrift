# One image, two kinds of process: `api` and `worker` in compose.yaml only
# differ in the command they run. Same code, so they can't get out of step.

FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.1 /uv /bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
# Dependencies first: this slow layer is rebuilt only when uv.lock changes,
# not on every edit of our code.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY README.md ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.12-slim
WORKDIR /app
# Not root: a bug in a dependency then can't change the image's own files.
RUN useradd --no-create-home app
COPY --from=build /app/.venv ./.venv
COPY alembic.ini ./
COPY alembic ./alembic
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1
# The image has no .git; every run must still record which code made it.
ARG CODE_VERSION=unknown
ENV CODE_VERSION=$CODE_VERSION
USER app
# Exec form ["..."]: the program gets SIGTERM itself. With the shell form, a
# shell would get it and not pass it on, so every stop would be a SIGKILL.
CMD ["searchdrift", "worker"]

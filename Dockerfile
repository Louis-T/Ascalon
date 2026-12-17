FROM python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.1 /uv /bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY README.md ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.13-slim
RUN useradd --system --uid 10001 ascalon
COPY --from=build /app/.venv /app/.venv
# Lance runs dozens of threads, and glibc gives each one its own heap, which keeps the
# memory freed by every write: without this limit memory grows with the rows written.
# glibc also keeps the large blocks a write or a cleaning frees, so memory stays at the
# highest it has been. Returning those over 1 MB saves a quarter of the memory, at no
# measurable cost in speed; 128 KB saved a little more, at more calls to the system.
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 MALLOC_ARENA_MAX=2 \
    MALLOC_MMAP_THRESHOLD_=1048576 MALLOC_TRIM_THRESHOLD_=1048576
# The commit the image is built from, shown on the Settings page and by /info. Last, so a
# new commit rebuilds nothing.
ARG COMMIT=unknown
ENV ASCALON_COMMIT=$COMMIT
USER ascalon
EXPOSE 8000
CMD ["ascalon"]

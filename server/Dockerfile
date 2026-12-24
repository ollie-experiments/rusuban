FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim AS build
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY rusuban ./rusuban
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.13-slim-bookworm
RUN useradd --uid 1000 --create-home rusuban && install -d -o rusuban /data
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH RUSUBAN_HOST=0.0.0.0 RUSUBAN_DATA_DIR=/data
USER rusuban
# last, so a new commit doesn't invalidate the layers above
ARG RUSUBAN_COMMIT=unknown
ENV RUSUBAN_COMMIT=$RUSUBAN_COMMIT
VOLUME /data
EXPOSE 8787
CMD ["rusuban"]

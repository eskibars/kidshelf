# kidshelf OPDS server. config.toml and the state folder are mounted, never baked in.
FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev
EXPOSE 8765
HEALTHCHECK --interval=1m --timeout=5s \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/healthz')"]
CMD ["/app/.venv/bin/kidshelf", "--config", "/app/config.toml", "--state", "/app/.state/kidshelf.json", \
     "serve", "--host", "0.0.0.0", "--port", "8765"]

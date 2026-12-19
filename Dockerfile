# Multi-stage Dockerfile: builds React frontend + packages Python FastAPI quant backend

FROM node:22-alpine AS web-builder
WORKDIR /app/web
COPY web/package.json web/package-lock.json* ./
RUN npm install --no-audit --no-fund
COPY web/ ./
RUN npm run build

FROM python:3.12-slim AS runtime
WORKDIR /app

ARG DEPLOYMENT_COMMIT=local

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    DEPLOYMENT_COMMIT=${DEPLOYMENT_COMMIT}

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl tzdata && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

COPY pyproject.toml uv.lock README.md ./
COPY config/ ./config/
COPY docs/ ./docs/
COPY src/ ./src/
COPY --from=web-builder /app/web/dist ./web/dist

RUN uv sync --frozen --no-dev --extra web

EXPOSE 8000

CMD ["/app/.venv/bin/qsys", "serve", "--host", "0.0.0.0", "--port", "8000"]

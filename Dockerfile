# Multi-stage Dockerfile: builds React frontend + packages Python FastAPI quant backend

FROM node:22-alpine AS web-builder
WORKDIR /app/web
COPY web/package.json web/package-lock.json* ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN npm run build

FROM python:3.12-slim AS runtime
WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl tzdata && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# Keep dependencies shared across code-only releases and out of uv's download cache.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --extra web --no-install-project --no-cache

COPY README.md ./
COPY src/ ./src/
RUN uv sync --frozen --no-dev --extra web --no-cache

COPY config/ ./config/
COPY docs/ ./docs/
COPY ["交易思路/回测报告/2026-12-29-双池云端发布/", "./交易思路/回测报告/2026-12-29-双池云端发布/"]
COPY ["交易思路/回测报告/2026-12-29-美股前向对照/", "./交易思路/回测报告/2026-12-29-美股前向对照/"]
COPY ["交易思路/回测报告/2026-12-29-成交容量核查/", "./交易思路/回测报告/2026-12-29-成交容量核查/"]
COPY ["交易思路/回测报告/2026-12-29-限量前向与退出对照/", "./交易思路/回测报告/2026-12-29-限量前向与退出对照/"]
COPY ["交易思路/回测报告/2026-12-29-首仓与商品前向对照/", "./交易思路/回测报告/2026-12-29-首仓与商品前向对照/"]
COPY ["交易思路/回测报告/2026-12-29-滚仓与资金效率/", "./交易思路/回测报告/2026-12-29-滚仓与资金效率/"]
COPY ["交易思路/回测报告/2026-12-29-首级预算与成交步长/", "./交易思路/回测报告/2026-12-29-首级预算与成交步长/"]
COPY ["交易思路/回测报告/2026-12-29-成交时点与资金占用/", "./交易思路/回测报告/2026-12-29-成交时点与资金占用/"]
COPY ["交易思路/回测报告/2026-12-29-共池与分账对照/双池收益对照.html", "./交易思路/回测报告/2026-12-29-共池与分账对照/"]
COPY ["交易思路/回测报告/2026-12-29-滚仓与首仓敏感性/滚仓与首仓敏感性.html", "./交易思路/回测报告/2026-12-29-滚仓与首仓敏感性/"]
COPY ["交易思路/回测报告/2026-12-29-风险预算与滚仓归因/风险预算与滚仓归因.html", "./交易思路/回测报告/2026-12-29-风险预算与滚仓归因/"]
COPY ["交易思路/回测报告/2026-12-29-趋势启动和确认/趋势启动和确认.html", "./交易思路/回测报告/2026-12-29-趋势启动和确认/"]
COPY ["交易思路/回测报告/2026-12-29-保护成交与日内风险/盈利追加与成交压力.html", "./交易思路/回测报告/2026-12-29-保护成交与日内风险/"]
COPY ["交易思路/回测报告/2026-12-30-分钟执行与盈利滚仓/分钟执行与盈利滚仓.html", "./交易思路/回测报告/2026-12-30-分钟执行与盈利滚仓/"]
COPY ["交易思路/回测报告/2026-12-30-被动超限与新仓准入/被动超限与新仓准入.html", "./交易思路/回测报告/2026-12-30-被动超限与新仓准入/"]
COPY ["交易思路/回测报告/2026-12-30-继续探索51/", "./交易思路/回测报告/2026-12-30-继续探索51/"]
COPY ["交易思路/回测报告/2026-12-30-继续探索52/", "./交易思路/回测报告/2026-12-30-继续探索52/"]
COPY --from=web-builder /app/web/dist ./web/dist

# A new revision must change runtime identity without invalidating the layers above.
ARG DEPLOYMENT_COMMIT=local
ENV DEPLOYMENT_COMMIT=${DEPLOYMENT_COMMIT}

EXPOSE 8000

CMD ["/app/.venv/bin/qsys", "serve", "--host", "0.0.0.0", "--port", "8000"]

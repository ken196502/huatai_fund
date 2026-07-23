# 华泰基金定时抓取 — 使用 Playwright 最小浏览器 chromium-headless-shell
FROM python:3.13-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    TZ=Asia/Hong_Kong

WORKDIR /app

# 安装 uv
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# Python 依赖
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

# 只安装体积最小的 headless-shell 及其系统依赖（不依赖本机 Chrome）
RUN uv run playwright install-deps chromium-headless-shell \
    && uv run playwright install chromium-headless-shell

COPY scripts ./scripts

RUN mkdir -p /app/output

VOLUME ["/app/output"]

CMD ["uv", "run", "python", "scripts/scheduler.py"]

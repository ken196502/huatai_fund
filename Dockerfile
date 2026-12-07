# 华泰基金定时抓取 — Playwright chromium-headless-shell（容器内固定 headless=True）
FROM python:3.13-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    TZ=Asia/Hong_Kong \
    HTSC_BROWSER=playwright-chromium

WORKDIR /app

# 安装 uv
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# Python 依赖
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

# 安装 headless-shell 及其系统依赖（容器内固定 headless，不用 headed）
RUN uv run playwright install-deps chromium-headless-shell \
    && uv run playwright install chromium-headless-shell

COPY scripts ./scripts

RUN mkdir -p /app/output

VOLUME ["/app/output"]

CMD ["uv", "run", "python", "scripts/scheduler.py"]

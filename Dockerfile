FROM docker.io/library/python:3.12-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM docker.io/library/python:3.12-slim
RUN groupadd --gid 1000 appuser \
    && useradd --uid 1000 --gid 1000 --no-create-home --shell /usr/sbin/nologin appuser \
    && mkdir -p /app/data \
    && chown 1000:1000 /app/data
WORKDIR /app
# 程式碼屬於 root，執行身分只能寫入 /app/data。
COPY --from=builder /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DB_PATH=/app/data/poe2_pricer.db
USER appuser
EXPOSE 8088
# 容器內須監聽 0.0.0.0 才能轉發連接埠；對外位址由 docker-compose.yml 的 BIND_HOST 限制。
# 這裡以參數指定，不設定 BIND_HOST=0.0.0.0，該值會被 config.py 拒絕。
# 存取日誌會記下完整網址，可能含誤填的憑證，因此停用。
CMD ["uvicorn", "poe2_pricer.web.app:app", "--host", "0.0.0.0", "--port", "8088", "--no-access-log"]

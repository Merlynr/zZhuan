FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

ARG PYPI_INDEX_URL=https://pypi.org/simple
ENV UV_INDEX_URL=${PYPI_INDEX_URL}

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

RUN python -m pip install --no-cache-dir --index-url "${PYPI_INDEX_URL}" "uv==0.13.9"

WORKDIR /app

COPY pyproject.toml IMPLEMENTATION_PLAN.md ./
COPY uv.lock* ./
COPY src/ ./src/

RUN uv sync --no-dev --no-cache \
    && (/app/.venv/bin/python -c "import httpx" || uv pip install --no-cache --python /app/.venv/bin/python "httpx>=0.28.0") \
    && rm -rf /root/.cache/uv \
    && mkdir -p /data

EXPOSE 8000

CMD ["uvicorn", "zzhuan.app:app", "--host", "0.0.0.0", "--port", "8000"]

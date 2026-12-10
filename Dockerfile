# worker のイメージ。hosted agent のコード（agent/）は入れない（Foundry に別にデプロイする）。
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1

RUN pip install --no-cache-dir uv==0.7.20

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
# deploy グループ（azure-ai-projects）と dev グループは入れない。
RUN uv sync --locked --no-default-groups --no-editable

RUN useradd --create-home --uid 10001 worker
USER worker

CMD ["/app/.venv/bin/python", "-m", "proactive_agent.worker"]

# worker、ingest、triage、dispatcher の共通のイメージ。PROACTIVE_ROLE で動かすものを選ぶ（src/proactive_agent/__main__.py）。
# hosted agent のコード（agent/）は入れない（Foundry に別にデプロイする）。
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1

RUN pip install --no-cache-dir uv==0.7.20

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
# ソース登録簿、担当割り当て、ルール（Git の YAML）。triage と ingest が読む。
COPY config ./config
# deploy グループ（azure-ai-projects）、console グループ（jinja2）、dev グループは入れない。
RUN uv sync --locked --no-default-groups --no-editable

RUN useradd --create-home --uid 10001 worker
USER worker

# ingest が待ち受ける。1024 より大きい番号にして、一般ユーザーで動かせるようにする。
EXPOSE 8080

CMD ["/app/.venv/bin/python", "-m", "proactive_agent"]

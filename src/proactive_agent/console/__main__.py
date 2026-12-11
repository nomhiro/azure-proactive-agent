"""運用コンソールを動かす。使い方: uv run python -m proactive_agent.console [--port 8765]

自分の Entra ID（az login）で、Key Vault の webhook の秘密と Cosmos DB を読む。
127.0.0.1 だけで待ち受ける。
"""

from __future__ import annotations

import argparse
import os
from collections.abc import Sequence

import httpx
import uvicorn
from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient

from proactive_agent.chat import ChatMessage, ChatThread
from proactive_agent.config import CosmosSettings, configure_logging, load_azd_env
from proactive_agent.console.app import Console, create_app
from proactive_agent.gateway import GITHUB_SOURCE
from proactive_agent.ingest_app import KeyVaultSecret
from proactive_agent.outbox import OutboxMessage
from proactive_agent.registry import config_dir_from_env, load_config
from proactive_agent.store import Containers, RunRecord
from proactive_agent.timers import Timer
from proactive_agent.triage import TriageDecision


class HttpxPoster:
    def __init__(self) -> None:
        # Ingest が 0 から起きる時間を含めて待つ（GitHub の上限は 10 秒だが、計測のため長く待つ）。
        self._http = httpx.Client(timeout=120)

    def post(self, url: str, body: bytes, headers: dict[str, str]) -> tuple[int, str]:
        response = self._http.post(url, content=body, headers=headers)
        return response.status_code, response.text[:300]


class CosmosTimeline:
    def __init__(self, containers: Containers) -> None:
        self._containers = containers

    def recent_decisions(self, limit: int) -> list[TriageDecision]:
        return self._containers.decisions.recent(limit)

    def runs_for(self, event_keys: Sequence[str]) -> list[RunRecord]:
        return self._containers.runs.for_event_keys(event_keys) if event_keys else []

    def all_timers(self) -> list[Timer]:
        return self._containers.timers.all()

    def recent_runs(self, limit: int) -> list[RunRecord]:
        return self._containers.runs.recent(limit)

    def recent_outbox(self, limit: int) -> list[OutboxMessage]:
        return self._containers.outbox.recent(limit)

    def recent_threads(self, limit: int) -> list[ChatThread]:
        return self._containers.chat.recent_threads(None, limit)

    def thread_messages(self, project_id: str, thread_id: str, limit: int) -> list[ChatMessage]:
        return self._containers.chat.recent_messages(project_id, thread_id, limit)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    configure_logging()
    load_azd_env()
    credential = DefaultAzureCredential()
    secret_name = load_config(config_dir_from_env()).sources.sources[GITHUB_SOURCE].secret_name
    console = Console(
        os.environ["AZURE_INGEST_URL"],
        KeyVaultSecret(
            SecretClient(os.environ["AZURE_KEY_VAULT_ENDPOINT"], credential), secret_name
        ),
        HttpxPoster(),
        CosmosTimeline(Containers(CosmosSettings.from_env(), credential)),
    )
    uvicorn.run(create_app(console), host="127.0.0.1", port=args.port, log_config=None)


if __name__ == "__main__":
    main()

"""運用コンソールを動かす。使い方: uv run python -m proactive_agent.console [--port 8765]

自分の Entra ID（az login）で、Key Vault の webhook の秘密と Cosmos DB を読み、Service Bus の
inbox に承認の結果を送る。127.0.0.1 だけで待ち受ける。
"""

from __future__ import annotations

import argparse
import os
from collections.abc import Sequence
from datetime import UTC, datetime

import httpx
import uvicorn
from azure.core.credentials import TokenCredential
from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient
from azure.servicebus import ServiceBusClient

from proactive_agent.approvals import load_approvals
from proactive_agent.chat import ChatMessage, ChatThread
from proactive_agent.config import CosmosSettings, Settings, configure_logging, load_azd_env
from proactive_agent.console.app import Console, create_app
from proactive_agent.console.approvals import ServiceBusApprovalDesk
from proactive_agent.console.rules import RuleDesk
from proactive_agent.gateway import GITHUB_SOURCE
from proactive_agent.identity import signed_in_oid
from proactive_agent.ingest_app import KeyVaultSecret
from proactive_agent.outbox import OutboxMessage
from proactive_agent.registry import config_dir_from_env, load_config
from proactive_agent.store import Containers, RunRecord
from proactive_agent.timers import Timer
from proactive_agent.tools import GATED_TOOLS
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


def build_console(credential: TokenCredential, servicebus: ServiceBusClient) -> Console:
    """本物のコンソール。環境変数（azd の出力）を読んでいる前提。確認の script も、これで組む。"""
    containers = Containers(CosmosSettings.from_env(), credential)
    config = load_config(config_dir_from_env())
    secret_name = config.sources.sources[GITHUB_SOURCE].secret_name
    rules = RuleDesk(
        containers.rules,
        containers.members,
        containers.decisions,
        containers.archive,
        config.ruleset.org,
        load_approvals(config_dir_from_env(), GATED_TOOLS).rules_activate,
        lambda: signed_in_oid(credential),
        sorted({a.project_id for a in config.assignments}),
        lambda: datetime.now(UTC),
    )
    return Console(
        os.environ["AZURE_INGEST_URL"],
        KeyVaultSecret(
            SecretClient(os.environ["AZURE_KEY_VAULT_ENDPOINT"], credential), secret_name
        ),
        HttpxPoster(),
        CosmosTimeline(containers),
        approvals=ServiceBusApprovalDesk(
            containers.outbox, servicebus, lambda: signed_in_oid(credential)
        ),
        rules=rules,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    configure_logging()
    load_azd_env()
    credential = DefaultAzureCredential()
    with ServiceBusClient(Settings.from_env().servicebus_fqdn, credential) as servicebus:
        console = build_console(credential, servicebus)
        uvicorn.run(create_app(console), host="127.0.0.1", port=args.port, log_config=None)


if __name__ == "__main__":
    main()

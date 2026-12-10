"""Service Bus を通さず、イベントを直接 run_batch に渡して1回の run を動かす（動作確認用）。

使い方: uv run python scripts/run_once.py --project checkout-demo --text "PR #12 が3日止まっている"
"""

from __future__ import annotations

import argparse
import uuid
from datetime import UTC, datetime

from azure.identity import DefaultAzureCredential
from azure.storage.blob import BlobServiceClient

from proactive_agent.agent_client import HostedAgentClient
from proactive_agent.config import Settings, configure_logging, load_azd_env
from proactive_agent.events import InboxEvent
from proactive_agent.memory import BlobStore
from proactive_agent.run import run_batch


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tenant", default="contoso")
    parser.add_argument("--project", default="checkout-demo")
    parser.add_argument("--text", action="append", required=True, help="イベントの本文（複数可）")
    args = parser.parse_args()

    configure_logging()
    load_azd_env()
    settings = Settings.from_env()
    credential = DefaultAzureCredential()
    events = [
        InboxEvent(
            event_id=str(uuid.uuid4()),
            tenant_id=args.tenant,
            project_id=args.project,
            kind="source",
            source="run_once",
            received_at=datetime.now(UTC),
            text=text,
        )
        for text in args.text
    ]
    store = BlobStore(
        BlobServiceClient(settings.blob_endpoint, credential=credential).get_container_client(
            settings.memory_container
        )
    )
    agent = HostedAgentClient(settings.foundry_project_endpoint, settings.agent_name, credential)
    result = run_batch(events, store, agent)
    print(f"run_id={result.run_id} round_trips={result.round_trips} tools={result.tool_names}")
    print(result.final_text)


if __name__ == "__main__":
    main()

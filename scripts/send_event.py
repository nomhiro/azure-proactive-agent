"""inbox に InboxEvent を送る（動作確認用。本来の書き手は Triage、Scheduler、Teams ボット）。

SessionId にプロジェクト ID、MessageId にイベント ID を入れる。

使い方: uv run python scripts/send_event.py --project checkout-demo --text "PR #12 が止まっている"
"""

from __future__ import annotations

import argparse
import uuid
from datetime import UTC, datetime

from azure.identity import DefaultAzureCredential
from azure.servicebus import ServiceBusClient, ServiceBusMessage

from proactive_agent.config import INBOX_QUEUE, Settings, load_azd_env
from proactive_agent.events import InboxEvent


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tenant", default="contoso")
    parser.add_argument("--project", default="checkout-demo")
    parser.add_argument("--text", action="append", required=True, help="イベントの本文（複数可）")
    args = parser.parse_args()

    load_azd_env()
    settings = Settings.from_env()
    messages = []
    for text in args.text:
        event = InboxEvent(
            event_id=str(uuid.uuid4()),
            tenant_id=args.tenant,
            project_id=args.project,
            kind="source",
            source="send_event",
            received_at=datetime.now(UTC),
            text=text,
        )
        messages.append(
            ServiceBusMessage(
                event.model_dump_json(exclude_none=True),
                message_id=event.event_id,
                session_id=event.project_id,
                content_type="application/json",
            )
        )
        print(f"送る: event_id={event.event_id} project={event.project_id} text={text!r}")
    with ServiceBusClient(settings.servicebus_fqdn, DefaultAzureCredential()) as client:
        with client.get_queue_sender(INBOX_QUEUE) as sender:
            sender.send_messages(messages)
    print(f"{len(messages)} 件を inbox に送った")


if __name__ == "__main__":
    main()

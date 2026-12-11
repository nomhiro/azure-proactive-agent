"""inbox への送信（設計書 4.3）。予定時刻に届く scheduled message（4.4）と、すぐ届く送信。"""

from __future__ import annotations

from datetime import datetime

from azure.servicebus import ServiceBusClient, ServiceBusMessage

from proactive_agent.config import INBOX_QUEUE
from proactive_agent.events import InboxEvent


class ServiceBusInboxSender:
    """すぐ届く送信。MessageId は event_id、SessionId は project_id（inbox の重複検出に任せる）。"""

    def __init__(self, client: ServiceBusClient) -> None:
        self._client = client

    def send(self, event: InboxEvent) -> None:
        message = ServiceBusMessage(
            event.model_dump_json(exclude_none=True),
            message_id=event.event_id,
            session_id=event.project_id,
            content_type="application/json",
        )
        with self._client.get_queue_sender(INBOX_QUEUE) as sender:
            sender.send_messages(message)


class ServiceBusInboxScheduler:
    """MessageId は event_id（回ごとに乱数が入る）、SessionId は project_id。

    sequence number は予定の間だけ有効で、取り消しに使う。届くと新しい番号が付く。
    """

    def __init__(self, client: ServiceBusClient) -> None:
        self._client = client

    def schedule(self, event: InboxEvent, due_at: datetime) -> int:
        message = ServiceBusMessage(
            event.model_dump_json(exclude_none=True),
            message_id=event.event_id,
            session_id=event.project_id,
            content_type="application/json",
        )
        with self._client.get_queue_sender(INBOX_QUEUE) as sender:
            return sender.schedule_messages(message, due_at)[0]

    def cancel(self, sequence_number: int) -> None:
        with self._client.get_queue_sender(INBOX_QUEUE) as sender:
            sender.cancel_scheduled_messages(sequence_number)

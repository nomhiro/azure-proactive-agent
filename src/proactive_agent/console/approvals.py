"""運用コンソールの承認の口。承認待ちは Cosmos DB の outbox から読み、approval_result は
Service Bus の inbox に送る（設計書 18章）。actor_id は az login の本人の oid を、押すたびに引く。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from azure.servicebus import ServiceBusClient, ServiceBusMessage

from proactive_agent.approvals import Suspension
from proactive_agent.config import INBOX_QUEUE
from proactive_agent.events import InboxEvent


class SuspensionSource(Protocol):
    def waiting_suspensions(self, project_id: str | None = None) -> list[Suspension]: ...

    def get_suspension(self, project_id: str, suspension_id: str) -> Suspension | None: ...


class ServiceBusApprovalDesk:
    def __init__(
        self, source: SuspensionSource, client: ServiceBusClient, actor: Callable[[], str]
    ) -> None:
        self._source = source
        self._client = client
        self._actor = actor

    def waiting(self) -> list[Suspension]:
        return self._source.waiting_suspensions()

    def get(self, project_id: str, suspension_id: str) -> Suspension | None:
        return self._source.get_suspension(project_id, suspension_id)

    def actor_id(self) -> str:
        return self._actor()

    def send(self, event: InboxEvent) -> None:
        """MessageId は event_id、SessionId は project_id。同じ event_id の二重の送信は弾かれる。"""
        message = ServiceBusMessage(
            event.model_dump_json(exclude_none=True),
            message_id=event.event_id,
            session_id=event.project_id,
            content_type="application/json",
        )
        with self._client.get_queue_sender(INBOX_QUEUE) as sender:
            sender.send_messages(message)

"""Outbox（設計書 4.8、17章）。run が「知らせたいこと」を書く場所と、dispatcher への配信の依頼。

Cosmos DB の `outbox`（/project_id）に、同じ run の OutboxMessage と RunReceipt を1回の
transactional batch で書く。受領証があれば、その run のイベントは「処理済み」で、エージェントを
もう一度呼ばない。配信の状態（status、attempts）は dispatcher が書く。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Literal

from azure.cosmos import ContainerProxy
from azure.cosmos.exceptions import CosmosResourceNotFoundError
from azure.servicebus import ServiceBusClient, ServiceBusMessage
from pydantic import BaseModel, ConfigDict

from proactive_agent.config import OUTBOX_QUEUE

OUTBOX = "outbox"
Channel = Literal["chat"]  # Teams は後で足す（ChannelAdapter を1つ足すだけ）
DeliveryStatus = Literal["pending", "sent", "failed"]


class OutboxMessage(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str  # message_id = f"{run_id}-{seq:02d}"。冪等キー
    type: Literal["message"] = "message"
    tenant_id: str
    project_id: str
    run_id: str
    seq: int
    channel: Channel
    thread_key: str
    text: str
    status: DeliveryStatus = "pending"
    created_at: datetime
    attempts: int = 0  # 配信を試した回数。試す前に数えるので、配信の直後に落ちても残る
    sent_at: datetime | None = None
    last_error: str | None = None


class RunReceipt(BaseModel):
    """run が終わった印。event_ids のどれかを含む束は、もうエージェントを呼ばない。"""

    model_config = ConfigDict(extra="ignore")

    id: str  # "rcpt-" + run_id
    type: Literal["receipt"] = "receipt"
    project_id: str
    run_id: str
    event_ids: list[str]
    outbox_ids: list[str]
    created_at: datetime


def message_id_for(run_id: str, seq: int) -> str:
    return f"{run_id}-{seq:02d}"


def receipt_id_for(run_id: str) -> str:
    return f"rcpt-{run_id}"


def _dump(model: BaseModel) -> dict[str, Any]:
    return model.model_dump(mode="json")


class CosmosOutboxStore:
    def __init__(self, container: ContainerProxy) -> None:
        self._container = container

    # ---- worker ----

    def commit_run(self, messages: Sequence[OutboxMessage], receipt: RunReceipt) -> None:
        """メッセージと受領証を、同じパーティションの1つのトランザクションで書く。

        batch は1回に 100 操作、2 MB まで。1 run の投稿は 10 件までなので収まる。
        1つでも失敗すると全部が取り消される（失敗した操作の理由は CosmosBatchOperationError）。
        """
        operations = [("create", (_dump(m),)) for m in messages]
        operations.append(("create", (_dump(receipt),)))
        self._container.execute_item_batch(
            batch_operations=operations, partition_key=receipt.project_id
        )

    def receipts_for(self, project_id: str, event_ids: Sequence[str]) -> list[RunReceipt]:
        """event_ids のどれかを含む受領証。run_id でなく event_id で引く。"""
        items = self._container.query_items(
            "SELECT * FROM c WHERE c.type = 'receipt' AND EXISTS "
            "(SELECT VALUE e FROM e IN c.event_ids WHERE ARRAY_CONTAINS(@ids, e))",
            parameters=[{"name": "@ids", "value": list(event_ids)}],
            partition_key=project_id,
        )
        return [RunReceipt.model_validate(i) for i in items]

    # ---- dispatcher ----

    def get(self, project_id: str, message_id: str) -> OutboxMessage | None:
        try:
            return OutboxMessage.model_validate(
                self._container.read_item(message_id, partition_key=project_id)
            )
        except CosmosResourceNotFoundError:
            return None

    def begin_attempt(self, message: OutboxMessage) -> OutboxMessage:
        """試した回数を1つ増やす（配信の前に）。増やした後の行を返す。"""
        updated = self._container.patch_item(
            message.id,
            partition_key=message.project_id,
            patch_operations=[{"op": "incr", "path": "/attempts", "value": 1}],
        )
        return OutboxMessage.model_validate(updated)

    def record_error(self, message: OutboxMessage, error: str) -> None:
        self._patch(message, [{"op": "set", "path": "/last_error", "value": error}])

    def mark_sent(self, message: OutboxMessage, at: datetime) -> None:
        self._patch(
            message,
            [
                {"op": "set", "path": "/status", "value": "sent"},
                {"op": "set", "path": "/sent_at", "value": at.isoformat()},
                {"op": "set", "path": "/last_error", "value": None},
            ],
        )

    def mark_failed(self, message: OutboxMessage, error: str) -> None:
        self._patch(
            message,
            [
                {"op": "set", "path": "/status", "value": "failed"},
                {"op": "set", "path": "/last_error", "value": error},
            ],
        )

    def _patch(self, message: OutboxMessage, operations: list[dict[str, Any]]) -> None:
        self._container.patch_item(
            message.id, partition_key=message.project_id, patch_operations=operations
        )

    # ---- コンソール ----

    def recent(self, limit: int) -> list[OutboxMessage]:
        items = self._container.query_items(
            "SELECT * FROM c WHERE c.type = 'message' "
            "ORDER BY c.created_at DESC OFFSET 0 LIMIT @limit",
            parameters=[{"name": "@limit", "value": limit}],
            enable_cross_partition_query=True,
        )
        return [OutboxMessage.model_validate(i) for i in items]


class ServiceBusDispatchQueue:
    """outbox キューへの「配信して」の依頼。SessionId は project_id、MessageId は message_id。

    Service Bus の重複検出には頼らない。同じ依頼が二度届いても、dispatcher が行の status を見て
    sent なら何もしない。
    """

    def __init__(self, client: ServiceBusClient) -> None:
        self._client = client

    def enqueue(self, project_id: str, message_ids: Sequence[str]) -> None:
        if not message_ids:
            return
        messages = [
            ServiceBusMessage(
                json.dumps({"project_id": project_id, "message_id": message_id}),
                message_id=message_id,
                session_id=project_id,
                content_type="application/json",
            )
            for message_id in message_ids
        ]
        with self._client.get_queue_sender(OUTBOX_QUEUE) as sender:
            sender.send_messages(messages)

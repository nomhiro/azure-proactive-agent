"""`sim` キューの scheduled message で、次に job を起こす（設計書 21.5、21.16）。

メッセージの本文は run id だけ。届くと job が起き、`receive` で 1 件受け取り（peek-lock）、処理が
終わってから完了にする。処理の途中で落ちると、ロックが切れてメッセージが再配信される。
同じ時刻に予約が重なっても、job は何度走っても冪等なので、害はない。
出典: https://learn.microsoft.com/azure/service-bus-messaging/message-sequencing#scheduled-messages
"""

from __future__ import annotations

import json
from datetime import datetime

from azure.servicebus import ServiceBusClient, ServiceBusMessage

from proactive_agent.sim.ports import WakeLease

SIM_QUEUE = "sim"
RECEIVE_WAIT_SECONDS = 5


class ServiceBusWakeQueue:
    def __init__(self, client: ServiceBusClient, queue: str = SIM_QUEUE) -> None:
        self._client = client
        self._queue = queue

    def schedule(self, run_id: str, at: datetime) -> None:
        message = ServiceBusMessage(json.dumps({"run_id": run_id}), content_type="application/json")
        with self._client.get_queue_sender(self._queue) as sender:
            sender.schedule_messages(message, at)

    def receive(self) -> WakeLease | None:
        receiver = self._client.get_queue_receiver(self._queue, max_wait_time=RECEIVE_WAIT_SECONDS)
        messages = receiver.receive_messages(max_message_count=1)
        if not messages:
            receiver.close()
            return None
        message = messages[0]
        run_id = json.loads(b"".join(message.body).decode())["run_id"]

        def complete() -> None:
            receiver.complete_message(message)
            receiver.close()

        return WakeLease(run_id, complete)

"""`sim` キューの scheduled message で、次に job を起こす（設計書 21.5、21.16）。

メッセージの本文は run id だけ。届くと job が起き、`receive` で 1 件受け取り（peek-lock）、処理が
終わってから完了にする。処理の途中で落ちると、ロックが切れてメッセージが再配信される。
同じ時刻に予約が重なっても、job は何度走っても冪等なので、害はない。
出典: https://learn.microsoft.com/azure/service-bus-messaging/message-sequencing#scheduled-messages
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

from azure.servicebus import AutoLockRenewer, ServiceBusClient, ServiceBusMessage

from proactive_agent.sim.ports import WakeLease

SIM_QUEUE = "sim"
RECEIVE_WAIT_SECONDS = 5
# モデルを何度も呼ぶ間、ロックを延ばす（dispatcher.py の LOCK_RENEW_SECONDS と同じ考え方）
LOCK_RENEW_SECONDS = 600


class ServiceBusWakeQueue:
    def __init__(self, client: ServiceBusClient, queue: str = SIM_QUEUE) -> None:
        self._client = client
        self._queue = queue

    def schedule(self, run_id: str, at: datetime) -> None:
        # MessageId は run id と時刻から決める。同じ予約を繰り返しても、キューの重複検出（infra で
        # 有効にする）で 1 件になる。なければ、予約のたびに別の起こす連鎖が 1 日じゅう並んで走る
        message = ServiceBusMessage(
            json.dumps({"run_id": run_id}),
            content_type="application/json",
            message_id=f"sim-wake-{run_id}-{at.astimezone(UTC):%Y%m%dT%H%M%SZ}",
        )
        with self._client.get_queue_sender(self._queue) as sender:
            sender.schedule_messages(message, at)

    def receive(self) -> WakeLease | None:
        renewer = AutoLockRenewer(max_lock_renewal_duration=LOCK_RENEW_SECONDS)
        receiver = self._client.get_queue_receiver(
            self._queue, max_wait_time=RECEIVE_WAIT_SECONDS, auto_lock_renewer=renewer
        )
        messages = receiver.receive_messages(max_message_count=1)
        if not messages:
            receiver.close()
            renewer.close()
            return None
        message = messages[0]
        run_id = json.loads(b"".join(message.body).decode())["run_id"]

        def complete() -> None:
            receiver.complete_message(message)
            receiver.close()
            renewer.close()

        return WakeLease(run_id, complete)

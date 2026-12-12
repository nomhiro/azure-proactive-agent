"""dispatcher。outbox キュー（Service Bus の session つき）の依頼を読んで、チャネルに配信する
（設計書 4.8、17章）。

1. 次の session（= 次のプロジェクト）のロックを取り、依頼を1件ずつ、届いた順に処理する
2. 依頼の行（Cosmos DB の outbox）を読む。sent なら何もせず complete する
3. 試した回数を1つ増やしてから、チャネルのアダプターで配信する
4. 一時的な失敗（429 相当）は、Retry-After か、ジッターつきの指数バックオフで、ロックを持ったまま
   数回やり直す。使い切ったら abandon し、Service Bus の再配信に任せる（上限を超えると DLQ）
5. 恒久的な失敗は、行を failed にして dead-letter にする
6. 成功したら行を sent にして complete する

「配信の直後、sent を書く前に落ちる」窓がある。チャットのアダプターは id が決まった「なければ作る」
なので、再配信で二重にならない。将来の Teams のアダプターは、この窓で少なくとも1回（二重がありうる）
になる（設計書 4.8）。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import signal
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Protocol

from azure.identity import DefaultAzureCredential
from azure.servicebus import (
    NEXT_AVAILABLE_SESSION,
    AutoLockRenewer,
    ServiceBusClient,
    ServiceBusReceivedMessage,
    ServiceBusReceiver,
)
from azure.servicebus.exceptions import OperationTimeoutError, ServiceBusError

from proactive_agent.chat import AGENT_AUTHOR, ApprovalCard, Author
from proactive_agent.config import (
    OUTBOX_QUEUE,
    DispatcherSettings,
    configure_logging,
    load_azd_env,
)
from proactive_agent.outbox import OutboxMessage
from proactive_agent.store import Containers

log = logging.getLogger(__name__)

SESSION_WAIT_SECONDS = 30
RECEIVE_WAIT_SECONDS = 2
FAILURE_BACKOFF_SECONDS = 10
LOCK_RENEW_SECONDS = 600  # 1つの session を持ち続ける上限（再試行の待ちを含む）
# ロックを持ったまま試す回数。transient=2 の注入（3回目で成功）が、abandon なしで収まる大きさ。
MAX_IN_PROCESS_ATTEMPTS = 5
BACKOFF_BASE_SECONDS = 1.0
BACKOFF_CAP_SECONDS = 30.0  # Retry-After がこれより長いときは待たずに abandon する

Outcome = Literal["delivered", "already_delivered"]


class TransientDeliveryError(Exception):
    """一時的な失敗（429 や 5xx 相当）。待てば通るかもしれない。"""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class PermanentDeliveryError(Exception):
    """やり直しても通らない失敗。行を failed にして dead-letter にする。"""


@dataclass(frozen=True)
class DeliveryContext:
    attempt: int  # 行に記録された試した回数（この試行を含む）
    delivery_count: int  # Service Bus の再配信の回数。最初の配信が 0


class ChannelAdapter(Protocol):
    """配信先の口。Teams は、同じ形のアダプターを足すだけで載せられる。"""

    def deliver(self, message: OutboxMessage, ctx: DeliveryContext) -> Outcome: ...


class ChatWriter(Protocol):
    def add_message(
        self,
        project_id: str,
        thread_key: str,
        *,
        message_id: str,
        author: Author,
        text: str,
        at: datetime,
        run_id: str | None = None,
        approval: ApprovalCard | None = None,
    ) -> bool: ...


class ChatAdapter:
    """チャットのコンテナーに、id = message_id で「なければ作る」。冪等なので二重にならない。"""

    def __init__(self, chat: ChatWriter, clock: Callable[[], datetime] | None = None) -> None:
        self._chat = chat
        self._clock = clock or (lambda: datetime.now(UTC))

    def deliver(self, message: OutboxMessage, ctx: DeliveryContext) -> Outcome:
        created = self._chat.add_message(
            message.project_id,
            message.thread_key,
            message_id=message.id,
            author=AGENT_AUTHOR,
            text=message.text,
            at=self._clock(),
            run_id=message.run_id,
            approval=message.approval,
        )
        if not created:
            log.info("message=%s はチャットにすでにある（conflict）。二重には書かない", message.id)
            return "already_delivered"
        return "delivered"


# ---- 障害の注入 ----


@dataclass(frozen=True)
class Faults:
    """環境変数 DISPATCH_FAULTS（例 `transient=2,crash_after_deliver=1`）。既定は無効。"""

    transient: int = 0  # 各メッセージの最初の N 回の配信を、429 相当の失敗にする
    crash_after_deliver: bool = False  # 最初の配信で、配信の直後、sent を書く前にプロセスを落とす

    @property
    def enabled(self) -> bool:
        return self.transient > 0 or self.crash_after_deliver


def parse_faults(spec: str | None) -> Faults:
    values: dict[str, int] = {}
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        name, sep, value = part.partition("=")
        if name not in ("transient", "crash_after_deliver") or not sep or not value.isdigit():
            raise ValueError(f"DISPATCH_FAULTS の項目 {part!r} が読めない")
        values[name] = int(value)
    return Faults(
        transient=values.get("transient", 0),
        crash_after_deliver=bool(values.get("crash_after_deliver", 0)),
    )


class FaultInjectingAdapter:
    """アダプターを包んで、決めた障害を起こす。判断は行に残した試した回数（attempts）だけで、
    プロセスが落ちて再起動しても同じに働く。

    落とす条件に Service Bus の delivery_count は使えない。プロセスが落ちて接続が切れると、
    未確定のメッセージは解放されて直ちに再配信され、delivery_count は増えない
    （Azure で確かめた。17.4）。delivery_count == 0 で落とすと、再起動のたびに落ちる。"""

    def __init__(
        self, inner: ChannelAdapter, faults: Faults, crash: Callable[[], None] | None = None
    ) -> None:
        self._inner = inner
        self._faults = faults
        self._crash = crash or _crash_process

    def deliver(self, message: OutboxMessage, ctx: DeliveryContext) -> Outcome:
        if ctx.attempt <= self._faults.transient:
            raise TransientDeliveryError(
                f"注入した一時的な失敗（429 相当）attempt={ctx.attempt}/{self._faults.transient}",
                retry_after=1.0,
            )
        outcome = self._inner.deliver(message, ctx)
        # transient の失敗を使い切った次の試行（最初に配信が通る試行）で、1回だけ落とす
        if self._faults.crash_after_deliver and ctx.attempt == self._faults.transient + 1:
            log.warning(
                "注入した障害: message=%s を配信した直後に落とす（sent は書かない）", message.id
            )
            self._crash()
        return outcome


def _crash_process() -> None:
    logging.shutdown()
    os._exit(137)


# ---- 配信 ----


class OutboxPort(Protocol):
    def get(self, project_id: str, message_id: str) -> OutboxMessage | None: ...

    def begin_attempt(self, message: OutboxMessage) -> OutboxMessage: ...

    def record_error(self, message: OutboxMessage, error: str) -> None: ...

    def mark_sent(self, message: OutboxMessage, at: datetime) -> None: ...

    def mark_failed(self, message: OutboxMessage, error: str) -> None: ...


class Receiver(Protocol):
    def complete_message(self, message: ServiceBusReceivedMessage) -> None: ...

    def abandon_message(self, message: ServiceBusReceivedMessage) -> None: ...

    def dead_letter_message(
        self, message: ServiceBusReceivedMessage, reason: str, error_description: str
    ) -> None: ...


@dataclass(frozen=True)
class DispatcherDeps:
    outbox: OutboxPort
    adapters: Mapping[str, ChannelAdapter]
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    sleep: Callable[[float], None] = time.sleep
    jitter: Callable[[float], float] = lambda delay: delay / 2 + random.uniform(0, delay / 2)
    max_attempts: int = MAX_IN_PROCESS_ATTEMPTS


Result = Literal["completed", "abandoned", "dead_lettered"]


def backoff_seconds(error: TransientDeliveryError, attempt: int, deps: DispatcherDeps) -> float:
    """Retry-After があればそれ、なければジッターつきの指数バックオフ（上限あり）。"""
    if error.retry_after is not None:
        return error.retry_after
    return deps.jitter(min(BACKOFF_CAP_SECONDS, BACKOFF_BASE_SECONDS * 2 ** (attempt - 1)))


def handle_message(
    receiver: Receiver, message: ServiceBusReceivedMessage, deps: DispatcherDeps, session_id: str
) -> Result:
    try:
        request = json.loads(b"".join(message.body))
        project_id, message_id = request["project_id"], request["message_id"]
        if project_id != session_id:
            raise ValueError(f"project_id {project_id} が session {session_id} と違う")
    except (ValueError, KeyError, TypeError) as e:
        log.error("dead-letter message_id=%s: 依頼として読めない: %s", message.message_id, e)
        receiver.dead_letter_message(message, "PoisonMessage", str(e))
        return "dead_lettered"

    row = deps.outbox.get(project_id, message_id)
    if row is None:
        # 行と受領証は依頼より先に書く。無いのは、あり得ない状態。
        log.error("dead-letter message=%s: outbox に行がない", message_id)
        receiver.dead_letter_message(message, "OutboxRowMissing", message_id)
        return "dead_lettered"
    if row.status != "pending":
        log.info("message=%s は %s なので何もしない（二重の依頼）", row.id, row.status)
        receiver.complete_message(message)
        return "completed"
    adapter = deps.adapters.get(row.channel)
    if adapter is None:
        deps.outbox.mark_failed(row, f"channel {row.channel} のアダプターがない")
        receiver.dead_letter_message(message, "NoAdapter", row.channel)
        return "dead_lettered"

    delivery_count = message.delivery_count or 0
    for attempt in range(1, deps.max_attempts + 1):
        row = deps.outbox.begin_attempt(row)
        log.info(
            "配信 message=%s channel=%s attempts=%d delivery_count=%d（プロセス内 %d/%d）",
            row.id,
            row.channel,
            row.attempts,
            delivery_count,
            attempt,
            deps.max_attempts,
        )
        try:
            outcome = adapter.deliver(row, DeliveryContext(row.attempts, delivery_count))
        except PermanentDeliveryError as e:
            log.error("恒久的な失敗 message=%s: %s", row.id, e)
            deps.outbox.mark_failed(row, str(e))
            receiver.dead_letter_message(message, "PermanentDeliveryError", str(e))
            return "dead_lettered"
        except Exception as e:
            transient = (
                e if isinstance(e, TransientDeliveryError) else TransientDeliveryError(repr(e))
            )
            deps.outbox.record_error(row, str(transient))
            wait = backoff_seconds(transient, attempt, deps)
            out_of_budget = attempt == deps.max_attempts or wait > BACKOFF_CAP_SECONDS
            log.warning(
                "一時的な失敗 message=%s: %s。%s",
                row.id,
                transient,
                "abandon して再配信に任せる" if out_of_budget else f"{wait:.1f} 秒後に再試行",
            )
            if out_of_budget:
                receiver.abandon_message(message)
                deps.sleep(FAILURE_BACKOFF_SECONDS)
                return "abandoned"
            deps.sleep(wait)
            continue
        deps.outbox.mark_sent(row, deps.clock())
        receiver.complete_message(message)
        log.info("sent message=%s（%s）attempts=%d", row.id, outcome, row.attempts)
        return "completed"
    raise AssertionError("到達しない")  # pragma: no cover


def serve_one_session(client: ServiceBusClient, deps: DispatcherDeps) -> None:
    renewer = AutoLockRenewer(max_lock_renewal_duration=LOCK_RENEW_SECONDS)
    try:
        with client.get_queue_receiver(
            OUTBOX_QUEUE,
            session_id=NEXT_AVAILABLE_SESSION,
            max_wait_time=SESSION_WAIT_SECONDS,
            auto_lock_renewer=renewer,
        ) as receiver:
            session_id = receiver.session.session_id
            _drain(receiver, session_id, deps)
    except OperationTimeoutError:
        pass  # 空いている session がない
    finally:
        renewer.close()


def _drain(receiver: ServiceBusReceiver, session_id: str, deps: DispatcherDeps) -> None:
    """届いた順に1件ずつ。abandon したら、順序を守るためにこの session を手放す。"""
    while True:
        received = receiver.receive_messages(
            max_message_count=1, max_wait_time=RECEIVE_WAIT_SECONDS
        )
        if not received:
            return
        message = received[0]
        log.info(
            "受信 session=%s message_id=%s delivery_count=%s",
            session_id,
            message.message_id,
            message.delivery_count,
        )
        try:
            result = handle_message(receiver, message, deps, session_id)
        except Exception:
            log.exception("session %s: 処理に失敗した。abandon して再配信に任せる", session_id)
            receiver.abandon_message(message)
            time.sleep(FAILURE_BACKOFF_SECONDS)
            return
        if result == "abandoned":
            return


def serve_forever(client: ServiceBusClient, deps: DispatcherDeps) -> None:
    while True:
        try:
            serve_one_session(client, deps)
        except ServiceBusError:
            log.exception("Service Bus のエラー。待ってやり直す")
            time.sleep(FAILURE_BACKOFF_SECONDS)


def _exit_on_sigterm(signum: int, frame: object) -> None:
    sys.exit(128 + signum)


def build_adapters(containers: Containers, faults: Faults) -> dict[str, ChannelAdapter]:
    chat: ChannelAdapter = ChatAdapter(containers.chat)
    if faults.enabled:
        chat = FaultInjectingAdapter(chat, faults)
    return {"chat": chat}


def main() -> None:
    signal.signal(signal.SIGTERM, _exit_on_sigterm)
    parser = argparse.ArgumentParser(description="outbox から配信する dispatcher")
    parser.add_argument("--azd-env", action="store_true", help="azd の環境変数を読む（ローカル用）")
    args = parser.parse_args()

    configure_logging()
    if args.azd_env:
        load_azd_env()
    faults = parse_faults(os.environ.get("DISPATCH_FAULTS"))
    if faults.enabled:
        log.warning("=" * 70)
        log.warning("DISPATCH_FAULTS が有効: %s。確認のための障害の注入。本番では外す", faults)
        log.warning("=" * 70)
    settings = DispatcherSettings.from_env()
    credential = DefaultAzureCredential()
    containers = Containers(settings.cosmos, credential)
    deps = DispatcherDeps(outbox=containers.outbox, adapters=build_adapters(containers, faults))
    log.info("dispatcher 開始 namespace=%s queue=%s", settings.servicebus_fqdn, OUTBOX_QUEUE)
    with ServiceBusClient(settings.servicebus_fqdn, credential) as client:
        serve_forever(client, deps)


if __name__ == "__main__":
    main()

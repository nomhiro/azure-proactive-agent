"""worker。inbox（Service Bus の session つきキュー）から run を動かす（設計書 4.3、4.9）。

1. 次の session（= 次のプロジェクト）のロックを取る。持つ間は同じプロジェクトの run が他に走らない
2. その時点で溜まっているメッセージを空になるまで受信する
3. 1回の run_batch に渡す
4. 成功したら全部 complete する。失敗したら abandon して、同じイベントでやり直す

状態の持ち主は Service Bus のロック1つにしてある。worker が落ちるとロックが切れ、
同じメッセージが delivery_count を増やして再配信される。run は途中からではなく最初からやり直す。
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import time
from collections.abc import Sequence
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
from azure.storage.blob import BlobServiceClient
from pydantic import ValidationError

from proactive_agent.agent_client import HostedAgentClient
from proactive_agent.config import (
    INBOX_QUEUE,
    CosmosSettings,
    Settings,
    configure_logging,
    load_azd_env,
)
from proactive_agent.events import InboxEvent, run_id_for
from proactive_agent.memory import BlobStore, MemoryStore
from proactive_agent.run import AgentPort, InvalidBatch, RunLimitExceeded, run_batch
from proactive_agent.store import Containers, RunRecord

log = logging.getLogger(__name__)

SESSION_WAIT_SECONDS = 30  # 空いている session を待つ時間
DRAIN_WAIT_SECONDS = 2  # 受信が空になったと見なすまでの待ち
MAX_MESSAGES_PER_RUN = 100
FAILURE_BACKOFF_SECONDS = 10


class RunLog(Protocol):
    def record(self, run: RunRecord) -> None: ...


class PoisonMessage(Exception):
    """読めないメッセージ。何度やり直しても同じなので dead-letter にする。"""


def parse_event(body: bytes, session_id: str) -> InboxEvent:
    try:
        event = InboxEvent.model_validate_json(body)
    except ValidationError as e:
        raise PoisonMessage(f"InboxEvent として読めない: {e.error_count()} 件の誤り") from e
    if event.project_id != session_id:
        raise PoisonMessage(f"project_id {event.project_id} が session {session_id} と違う")
    return event


def drain(receiver: ServiceBusReceiver) -> list[ServiceBusReceivedMessage]:
    """空の受信が返るまで、短い受信を繰り返す。run に渡す束の大きさには上限を置く。"""
    messages: list[ServiceBusReceivedMessage] = []
    while len(messages) < MAX_MESSAGES_PER_RUN:
        received = receiver.receive_messages(
            max_message_count=MAX_MESSAGES_PER_RUN - len(messages),
            max_wait_time=DRAIN_WAIT_SECONDS,
        )
        if not received:
            break
        messages.extend(received)
    return messages


def serve_one_session(
    client: ServiceBusClient,
    store: MemoryStore,
    agent: AgentPort,
    runs: RunLog,
    *,
    run_max_seconds: float,
) -> None:
    """次の session を1つ受け取って処理する。空いている session がなければ何もしない。"""
    renewer = AutoLockRenewer(max_lock_renewal_duration=run_max_seconds)
    try:
        # NEXT_AVAILABLE_SESSION のとき、auto_lock_renewer は session のロックに効く。
        with client.get_queue_receiver(
            INBOX_QUEUE,
            session_id=NEXT_AVAILABLE_SESSION,
            max_wait_time=SESSION_WAIT_SECONDS,
            auto_lock_renewer=renewer,
        ) as receiver:
            session_id = receiver.session.session_id
            messages = drain(receiver)
            if messages:
                _handle(receiver, session_id, messages, store, agent, runs)
    except OperationTimeoutError:
        pass  # 空いている session がない
    finally:
        renewer.close()


def _handle(
    receiver: ServiceBusReceiver,
    session_id: str,
    messages: Sequence[ServiceBusReceivedMessage],
    store: MemoryStore,
    agent: AgentPort,
    runs: RunLog,
) -> None:
    for m in messages:
        log.info(
            "受信 session=%s message_id=%s delivery_count=%d",
            session_id,
            m.message_id,
            m.delivery_count,
        )
    good: list[tuple[ServiceBusReceivedMessage, InboxEvent]] = []
    for m in messages:
        try:
            good.append((m, parse_event(b"".join(m.body), session_id)))
        except PoisonMessage as e:
            log.error("dead-letter message_id=%s: %s", m.message_id, e)
            receiver.dead_letter_message(m, reason="PoisonMessage", error_description=str(e))
    if not good:
        return

    events = [event for _, event in good]
    log.info(
        "session %s: %d 件を1回の run にまとめる event_ids=%s",
        session_id,
        len(events),
        [e.event_id for e in events],
    )
    run = RunRecord(
        id=run_id_for(events),
        project_id=session_id,
        tenant_id=events[0].tenant_id,
        event_ids=sorted({e.event_id for e in events}),
        event_keys=sorted({e.event_key for e in events if e.event_key}),
        status="started",
        started_at=datetime.now(UTC),
    )
    _record(runs, run)
    try:
        result = run_batch(events, store, agent)
    except (RunLimitExceeded, InvalidBatch) as e:
        _record(runs, _finished(run, "failed", error=f"{type(e).__name__}: {e}"))
        # 同じ入力でやり直しても直らない。
        log.error("session %s: run を打ち切って dead-letter にする: %s", session_id, e)
        for m, _ in good:
            receiver.dead_letter_message(m, reason=type(e).__name__, error_description=str(e))
        return
    except Exception as e:
        _record(runs, _finished(run, "failed", error=f"{type(e).__name__}: {e}"))
        log.exception("session %s: run が失敗した。abandon して再配信に任せる", session_id)
        for m, _ in good:
            receiver.abandon_message(m)
        time.sleep(FAILURE_BACKOFF_SECONDS)
        return

    _record(
        runs,
        _finished(
            run, "completed", round_trips=result.round_trips, tool_names=list(result.tool_names)
        ),
    )
    for m, _ in good:
        receiver.complete_message(m)
    log.info("session %s: run %s の %d 件を complete した", session_id, result.run_id, len(good))


def _finished(
    run: RunRecord, status: Literal["completed", "failed"], **fields: object
) -> RunRecord:
    return run.model_copy(update={"status": status, "finished_at": datetime.now(UTC), **fields})


def _record(runs: RunLog, run: RunRecord) -> None:
    """run の記録は診断のためで、書けなくても run は止めない。"""
    try:
        runs.record(run)
    except Exception:
        log.warning("run %s の記録（%s）を書けなかった", run.id, run.status, exc_info=True)


def serve_forever(
    client: ServiceBusClient,
    store: MemoryStore,
    agent: AgentPort,
    runs: RunLog,
    *,
    run_max_seconds: float,
) -> None:
    while True:
        try:
            serve_one_session(client, store, agent, runs, run_max_seconds=run_max_seconds)
        except ServiceBusError:
            log.exception("Service Bus のエラー。待ってやり直す")
            time.sleep(FAILURE_BACKOFF_SECONDS)


def _exit_on_sigterm(signum: int, frame: object) -> None:
    """コンテナの停止（revision の再起動やスケールイン）。進行中の run は捨てて終わる。

    SystemExit が finally を通るので、hosted agent の session は止まり、ロックは手放される。
    complete していないメッセージは別の worker に再配信される（run は最初からやり直す）。
    PID 1 は SIGTERM の既定の動作を持たないので、ハンドラーがないと猶予の30秒まで止まらない。
    """
    sys.exit(128 + signum)


def main() -> None:
    signal.signal(signal.SIGTERM, _exit_on_sigterm)
    parser = argparse.ArgumentParser(description="inbox から run を動かす worker")
    parser.add_argument("--azd-env", action="store_true", help="azd の環境変数を読む（ローカル用）")
    args = parser.parse_args()

    configure_logging()
    if args.azd_env:
        load_azd_env()
    settings = Settings.from_env()
    credential = DefaultAzureCredential()  # Container Apps では AZURE_CLIENT_ID の Managed Identity
    store = BlobStore(
        BlobServiceClient(settings.blob_endpoint, credential=credential).get_container_client(
            settings.memory_container
        )
    )
    agent = HostedAgentClient(settings.foundry_project_endpoint, settings.agent_name, credential)
    runs = Containers(CosmosSettings.from_env(), credential).runs
    run_max_seconds = float(os.environ.get("WORKER_RUN_MAX_SECONDS", "900"))
    log.info("worker 開始 namespace=%s queue=%s", settings.servicebus_fqdn, INBOX_QUEUE)
    with ServiceBusClient(settings.servicebus_fqdn, credential) as client:
        serve_forever(client, store, agent, runs, run_max_seconds=run_max_seconds)


if __name__ == "__main__":
    main()

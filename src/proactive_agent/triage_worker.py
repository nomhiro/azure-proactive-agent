"""Triage の受信ループ。events キューから1件ずつ取り出して triage_one に渡す（設計書 4.2）。

peek-lock で受信し、判断を判断ログに保存して配信してから complete する。途中で落ちたら
メッセージは再配信され、triage_one が保存した判断で続きから進める。
Triage は memory を読むだけで、書かない（Blob には Storage Blob Data Reader しか付けない）。
プロジェクトのルールは Cosmos DB の有効な版を 30 秒ごとに読み直す（M6）。受信の待ちが明けるたびにも
読み直すので、メッセージが来ない間も、有効化と切り戻しがログに出る。
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import signal
import sys
import time
from collections.abc import Callable

from azure.identity import DefaultAzureCredential
from azure.servicebus import ServiceBusClient, ServiceBusMessage, ServiceBusReceiver
from azure.servicebus.exceptions import ServiceBusError
from azure.storage.blob import BlobServiceClient
from pydantic import ValidationError

from proactive_agent.active_rules import CachedProjectRules
from proactive_agent.config import (
    EVENTS_QUEUE,
    INBOX_QUEUE,
    TriageSettings,
    configure_logging,
    load_azd_env,
)
from proactive_agent.decisions_client import TOKEN_SCOPE, DecisionsClient
from proactive_agent.events import InboxEvent
from proactive_agent.gateway import GatewayEvent
from proactive_agent.memory import BlobStore, Memory, MemoryScope
from proactive_agent.registry import config_dir_from_env, load_config
from proactive_agent.store import Containers
from proactive_agent.triage import TriageDeps, triage_one

log = logging.getLogger(__name__)

WAIT_SECONDS = 30
FAILURE_BACKOFF_SECONDS = 10


class PoisonMessage(Exception):
    """読めないメッセージ。何度やり直しても同じなので dead-letter にする。"""


def parse_event(body: bytes, message_id: str | None) -> GatewayEvent:
    try:
        event = GatewayEvent.model_validate_json(body)
    except ValidationError as e:
        raise PoisonMessage(f"GatewayEvent として読めない: {e.error_count()} 件の誤り") from e
    # MessageId は「event_key.受け付けごとの乱数」（ingest_app.events_message_id）。
    if not (message_id or "").startswith(event.event_key + "."):
        raise PoisonMessage(f"MessageId {message_id} が event_key {event.event_key} で始まらない")
    return event


def handle_message(receiver: ServiceBusReceiver, message, deps: TriageDeps) -> None:
    try:
        event = parse_event(b"".join(message.body), message.message_id)
    except PoisonMessage as e:
        log.error("dead-letter message_id=%s: %s", message.message_id, e)
        receiver.dead_letter_message(message, reason="PoisonMessage", error_description=str(e))
        return
    try:
        decisions = triage_one(event, message.sequence_number, deps)
    except Exception:
        log.exception(
            "判断に失敗した。abandon して再配信に任せる event_key=%s delivery_count=%d",
            event.event_key,
            message.delivery_count,
        )
        receiver.abandon_message(message)
        time.sleep(FAILURE_BACKOFF_SECONDS)
        return
    for d in decisions:
        log.info(
            "判断 event_key=%s project=%s decision=%s by=%s rule=%s status=%s seq=%d id=%s",
            d.event_key,
            d.project_id,
            d.decision,
            d.decided_by,
            d.rule_id,
            d.status,
            d.sequence_number,
            d.id,
        )
    receiver.complete_message(message)


def serve_forever(
    client: ServiceBusClient, deps: TriageDeps, refresh_rules: Callable[[], None]
) -> None:
    while True:
        refresh_rules()
        try:
            with client.get_queue_receiver(EVENTS_QUEUE, max_wait_time=WAIT_SECONDS) as receiver:
                for message in receiver.receive_messages(
                    max_message_count=1, max_wait_time=WAIT_SECONDS
                ):
                    handle_message(receiver, message, deps)
        except ServiceBusError:
            log.exception("Service Bus のエラー。待ってやり直す")
            time.sleep(FAILURE_BACKOFF_SECONDS)


class ServiceBusInboxSender:
    """inbox に送る。MessageId は event_id（決定的）で、inbox の重複検出が二重送信を弾く。"""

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


def log_token_identity(credential: DefaultAzureCredential, scope: str) -> None:
    """どの ID で呼んでいるかを、トークンの claim（oid、appid）でログに残す。値は秘密ではない。"""
    token = credential.get_token(scope).token
    payload = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    log.info(
        "トークンの ID oid=%s appid=%s idtyp=%s aud=%s",
        claims.get("oid"),
        claims.get("appid"),
        claims.get("idtyp"),
        claims.get("aud"),
    )


def _exit_on_sigterm(signum: int, frame: object) -> None:
    sys.exit(128 + signum)


def main() -> None:
    signal.signal(signal.SIGTERM, _exit_on_sigterm)

    parser = argparse.ArgumentParser(description="events から Triage を動かす")
    parser.add_argument("--azd-env", action="store_true", help="azd の環境変数を読む（ローカル用）")
    args = parser.parse_args()

    configure_logging()
    if args.azd_env:
        load_azd_env()
    settings = TriageSettings.from_env()
    credential = DefaultAzureCredential()  # Container Apps では AZURE_CLIENT_ID の Managed Identity
    config = load_config(config_dir_from_env())
    containers = Containers(settings.cosmos, credential)
    rules = CachedProjectRules(containers.rules, config.ruleset.org)
    blobs = BlobStore(
        BlobServiceClient(settings.blob_endpoint, credential=credential).get_container_client(
            settings.memory_container
        )
    )

    def charter(tenant_id: str, project_id: str) -> str:
        return Memory(MemoryScope(tenant_id, project_id), blobs).read("charter.md") or ""

    with ServiceBusClient(settings.servicebus_fqdn, credential) as client:
        deps = TriageDeps(
            config=config,
            decisions=containers.decisions,
            pending=containers.pending,
            inbox=ServiceBusInboxSender(client),
            model=DecisionsClient(
                settings.decisions_endpoint, settings.model_deployment, credential
            ),
            charter=charter,
            rules=rules,
            archive=containers.archive,
            collapse=containers.collapse,
            workplace=containers.workplace,
        )
        log_token_identity(credential, TOKEN_SCOPE)
        log.info(
            "triage 開始 queue=%s org_ruleset=%s model=%s",
            EVENTS_QUEUE,
            config.ruleset.version,
            settings.model_deployment,
        )
        serve_forever(client, deps, rules.refresh_due)


if __name__ == "__main__":
    main()

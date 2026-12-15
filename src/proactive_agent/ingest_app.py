"""Ingest。GitHub の webhook と模擬の職場の記録の変化を、CloudEvent にして events キューに入れる。

GitHub（`POST /github`）は署名を検証する。模擬の職場（`POST /workplace`）は、組み込みの認証が付ける
呼び出した主体の ID を、設定した模擬の job の ID と比べる（sim_auth.py、設計書 21.16）。

検証してキューに入れたら 202 を返す。重い処理はしない（設計書 4.1）。GitHub は 10 秒以内の 2xx を
求める（M2 の 15.7）。Cosmos DB には書かない。同じイベントが2回届いても Ingest では捨てない。
重複の判定は Triage の判断ログだけが持ち、捨てた重複も判断ログに残す（設計書 8章 M2 の「全件」）。
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from threading import Lock
from typing import Protocol

import uvicorn
from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient
from azure.servicebus import ServiceBusClient, ServiceBusMessage
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from proactive_agent.config import EVENTS_QUEUE, IngestSettings, configure_logging
from proactive_agent.gateway import (
    GITHUB_SOURCE,
    MAX_BODY_BYTES,
    Accepted,
    GatewayEvent,
    Ignored,
    SourceRegistry,
    ingest_github,
    ingest_workplace,
)
from proactive_agent.registry import config_dir_from_env, load_config
from proactive_agent.sim_auth import DENIAL_STATUS, check_sim_writer

log = logging.getLogger(__name__)

SECRET_CACHE_SECONDS = 300


class SecretUnavailable(Exception):
    """署名の鍵を読めない、または空。鍵がないときは何も受け付けない（fail closed）。"""


class EventSender(Protocol):
    def send(self, event: GatewayEvent) -> None: ...


class KeyVaultSecret:
    """Key Vault の secret を一定時間だけ覚える。失敗や空の値は覚えない。"""

    def __init__(self, client: SecretClient, name: str, ttl_seconds: float = SECRET_CACHE_SECONDS):
        self._client = client
        self._name = name
        self._ttl = ttl_seconds
        self._cached: tuple[float, bytes] | None = None
        self._lock = Lock()

    def __call__(self) -> bytes:
        with self._lock:
            now = time.monotonic()
            if self._cached and now - self._cached[0] < self._ttl:
                return self._cached[1]
            try:
                value = self._client.get_secret(self._name).value
            except Exception as e:
                raise SecretUnavailable(f"{self._name} を読めない: {type(e).__name__}") from e
            if not value:
                raise SecretUnavailable(f"{self._name} が空")
            self._cached = (now, value.encode())
            return self._cached[1]


def events_message_id(event_key: str) -> str:
    """events の MessageId。先頭が event_key で、受け付けごとに違う（Triage が先頭を確かめる）。"""
    return f"{event_key}.{uuid.uuid4().hex}"


class ServiceBusEventSender:
    """events キューに送る。

    MessageId は受け付けるたびに変える。event_key だけにすると、窓の中の重複を Service Bus が
    黙って捨て、判断ログに残らない。SDK が同じ送信を再試行したときは同じ MessageId なので、
    その二重送信は events の重複検出が弾く。
    """

    def __init__(self, client: ServiceBusClient) -> None:
        self._client = client

    def send(self, event: GatewayEvent) -> None:
        message = ServiceBusMessage(
            event.model_dump_json(exclude_none=True),
            message_id=events_message_id(event.event_key),
            content_type="application/cloudevents+json",
        )
        with self._client.get_queue_sender(EVENTS_QUEUE) as sender:
            sender.send_messages(message)


def create_app(
    registry: SourceRegistry,
    secret: Callable[[], bytes],
    sender: EventSender,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    sim_writer_id: str | None = None,
) -> FastAPI:
    app = FastAPI(title="proactive-agent ingest", docs_url=None, redoc_url=None, openapi_url=None)

    def process(headers: dict[str, str], raw_body: bytes) -> JSONResponse:
        try:
            key = secret()
        except SecretUnavailable as e:
            log.error("署名の鍵がないので受け付けない: %s", e)
            return JSONResponse({"error": "署名の鍵を読めない"}, status_code=503)

        delivery = headers.get("x-github-delivery", "-")
        result = ingest_github(headers, raw_body, key, registry, clock())
        if isinstance(result, Ignored):
            log.info("無視 delivery=%s reason=%s", delivery, result.reason)
            return JSONResponse({"status": "ignored", "reason": result.reason})
        if not isinstance(result, Accepted):
            log.warning(
                "拒否 delivery=%s status=%d reason=%s", delivery, result.status, result.reason
            )
            return JSONResponse({"error": result.reason}, status_code=result.status)

        return enqueue(result.event, delivery)

    def enqueue(event: GatewayEvent, delivery: str) -> JSONResponse:
        try:
            sender.send(event)
        except Exception:
            log.exception(
                "events に送れなかった delivery=%s event_key=%s", delivery, event.event_key
            )
            return JSONResponse({"error": "キューに入れられない"}, status_code=503)
        log.info("受付 delivery=%s event_key=%s type=%s", delivery, event.event_key, event.type)
        return JSONResponse({"status": "accepted", "event_key": event.event_key}, status_code=202)

    def process_workplace(raw_body: bytes) -> JSONResponse:
        result = ingest_workplace(raw_body, registry)
        if not isinstance(result, Accepted):
            log.warning("拒否 workplace status=%d reason=%s", result.status, result.reason)
            return JSONResponse({"error": result.reason}, status_code=result.status)
        return enqueue(result.event, result.event.id)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/github")
    async def github(request: Request) -> JSONResponse:
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
            return JSONResponse({"error": "本文が大きすぎる"}, status_code=413)
        raw_body = await request.body()
        return await run_in_threadpool(process, dict(request.headers), raw_body)

    @app.post("/workplace")
    async def workplace(request: Request) -> JSONResponse:
        # 呼び出した主体が模擬の job か。本文を読む前に確かめる。設定がなければ全部断る
        verdict = check_sim_writer(request.headers, sim_writer_id)
        if verdict != "ok":
            log.warning("workplace を断った: %s", verdict)
            return JSONResponse({"error": "この主体は受け付けない"}, DENIAL_STATUS[verdict])
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
            return JSONResponse({"error": "本文が大きすぎる"}, status_code=413)
        raw_body = await request.body()
        return await run_in_threadpool(process_workplace, raw_body)

    return app


def main() -> None:
    configure_logging()
    settings = IngestSettings.from_env()
    config = load_config(config_dir_from_env())
    credential = DefaultAzureCredential()  # Container Apps では AZURE_CLIENT_ID の Managed Identity
    secret = KeyVaultSecret(
        SecretClient(settings.key_vault_endpoint, credential),
        config.sources.hmac_secret_name(GITHUB_SOURCE),
    )
    client = ServiceBusClient(settings.servicebus_fqdn, credential)
    app = create_app(
        config.sources,
        secret,
        ServiceBusEventSender(client),
        sim_writer_id=settings.sim_writer_id,
    )
    log.info("ingest 開始 port=%d queue=%s", settings.port, EVENTS_QUEUE)
    uvicorn.run(app, host="0.0.0.0", port=settings.port, log_config=None)


if __name__ == "__main__":
    main()

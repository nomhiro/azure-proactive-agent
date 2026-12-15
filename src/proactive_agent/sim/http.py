"""模擬の job が入れる 2 つの所（設計書 21.16 の 1）の HTTP クライアント。

- ingest の `POST /workplace`（業務システムの記録の変化）
- チャットアプリの `/sim/projects/{project}/messages` と `/channel`

どちらも、job の Managed Identity の bearer トークンを付ける。トークンの宛先（audience）は設定で、
Container Apps の組み込みの認証（Entra）が検証する。呼び出した主体の確認はアプリの側にある。
"""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx
from azure.core.credentials import TokenCredential

from proactive_agent.sim.model import ChannelMessage, ChannelThread, PostedMessage

log = logging.getLogger(__name__)

RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
MAX_ATTEMPTS = 3
# ingest とチャットアプリは 0 台まで縮む。起き上がりは組み込みの認証まで含めて 30 秒を超えた
# （2026-12-16 の 8:00、33 秒）。1 回の待ちはそれより長くし、切れたらやり直す。
# どちらの入口も、同じ ID の再送で記録や書き込みが増えない。
DEFAULT_TIMEOUT_SECONDS = 90.0


class SimHttpError(Exception):
    def __init__(self, status: int, url: str, body: str) -> None:
        super().__init__(f"{url} が HTTP {status} を返した: {body[:300]}")
        self.status = status


class _Bearer:
    def __init__(
        self,
        base_url: str,
        audience: str,
        credential: TokenCredential,
        http: httpx.Client | None,
        timeout_seconds: float,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._scope = f"{audience.rstrip('/')}/.default"
        self._credential = credential
        self._http = http or httpx.Client(timeout=timeout_seconds)

    def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        url = f"{self._base}{path}"
        for attempt in range(1, MAX_ATTEMPTS + 1):
            token = self._credential.get_token(self._scope).token
            try:
                response = self._http.request(
                    method, url, headers={"Authorization": f"Bearer {token}"}, **kwargs
                )
            except httpx.TransportError as error:
                if attempt == MAX_ATTEMPTS:
                    raise
                log.warning("%s に届かなかった（%s）。やり直す", url, type(error).__name__)
                time.sleep(2**attempt)
                continue
            if response.status_code in RETRY_STATUS and attempt < MAX_ATTEMPTS:
                log.warning("%s が HTTP %d を返した。やり直す", url, response.status_code)
                time.sleep(2**attempt)
                continue
            if response.status_code >= 400:
                raise SimHttpError(response.status_code, url, response.text)
            return response
        raise AssertionError("到達しない")


class HttpWorkplaceIngest:
    def __init__(
        self,
        base_url: str,
        audience: str,
        credential: TokenCredential,
        *,
        http: httpx.Client | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._bearer = _Bearer(base_url, audience, credential, http, timeout_seconds)

    def send(self, envelope: dict[str, Any]) -> None:
        self._bearer.request("POST", "/workplace", json=envelope)


class HttpSimChat:
    def __init__(
        self,
        base_url: str,
        audience: str,
        credential: TokenCredential,
        *,
        http: httpx.Client | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._bearer = _Bearer(base_url, audience, credential, http, timeout_seconds)

    def post_message(
        self, project_id: str, persona_id: str, message_id: str, text: str, thread_id: str | None
    ) -> PostedMessage:
        body = {
            "persona_id": persona_id,
            "message_id": message_id,
            "text": text,
            "thread_id": thread_id,
        }
        response = self._bearer.request("POST", f"/sim/projects/{project_id}/messages", json=body)
        return PostedMessage.model_validate(response.json())

    def channel(self, project_id: str, persona_id: str) -> list[ChannelThread]:
        response = self._bearer.request(
            "GET", f"/sim/projects/{project_id}/channel", params={"persona_id": persona_id}
        )
        return [
            ChannelThread(
                id=t["id"],
                key=t["key"],
                title=t["title"],
                messages=tuple(
                    sorted(
                        (
                            ChannelMessage(
                                id=m["id"],
                                kind=m["kind"],
                                name=m["name"],
                                text=m["text"],
                                created_at=m["created_at"],
                            )
                            for m in t["messages"]
                        ),
                        key=lambda m: (m.created_at, m.id),
                    )
                ),
            )
            for t in response.json()
        ]

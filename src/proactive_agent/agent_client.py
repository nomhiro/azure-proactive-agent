"""hosted agent の Responses エンドポイントを呼ぶ（設計書 4.9）。

エンドポイントとトークンの宛先は、2026-12-10 に Japan East で動かして確かめたもの。
"""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx
from azure.core.credentials import TokenCredential

from proactive_agent.turns import AgentTurn, parse_turn

log = logging.getLogger(__name__)

API_VERSION = "v1"
TOKEN_SCOPE = "https://ai.azure.com/.default"
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
MAX_ATTEMPTS = 3


class AgentHttpError(Exception):
    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"hosted agent が HTTP {status} を返した: {body[:300]}")
        self.status = status


class HostedAgentClient:
    def __init__(
        self,
        project_endpoint: str,
        agent_name: str,
        credential: TokenCredential,
        *,
        timeout_seconds: float = 300,
    ) -> None:
        self._agent_url = f"{project_endpoint.rstrip('/')}/agents/{agent_name}/endpoint"
        self._credential = credential
        self._http = httpx.Client(timeout=timeout_seconds)

    def start_conversation(self) -> str:
        body = self._post(f"{self._agent_url}/protocols/openai/conversations", {})
        return body["id"]

    def respond(self, conversation_id: str, input: str | list[dict[str, str]]) -> AgentTurn:
        body = self._post(
            f"{self._agent_url}/protocols/openai/responses",
            {"conversation": conversation_id, "stream": False, "input": input},
        )
        return parse_turn(body)

    def respond_after(self, previous_response_id: str, input: list[dict[str, str]]) -> AgentTurn:
        """前の応答から枝分かれして続ける。会話（conversation）には渡さない。

        承認待ちで止めた run の再開に使う。同じ応答から何度でも枝分かれできる（やり直しが安全）。
        conversation と previous_response_id を同時に渡すと 400 になる（M5 の試作、18章）。
        """
        body = self._post(
            f"{self._agent_url}/protocols/openai/responses",
            {"previous_response_id": previous_response_id, "stream": False, "input": input},
        )
        return parse_turn(body)

    def stop_session(self, session_id: str) -> None:
        self._post(f"{self._agent_url}/sessions/{session_id}:stop", None)

    def _post(self, url: str, payload: dict[str, Any] | None) -> dict[str, Any]:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            token = self._credential.get_token(TOKEN_SCOPE).token
            response = self._http.post(
                url,
                params={"api-version": API_VERSION},
                headers={"Authorization": f"Bearer {token}"},
                json=payload,
            )
            if response.status_code in RETRY_STATUS and attempt < MAX_ATTEMPTS:
                log.warning("hosted agent が HTTP %d を返した。やり直す", response.status_code)
                time.sleep(2**attempt)
                continue
            if response.status_code >= 400:
                raise AgentHttpError(response.status_code, response.text)
            return response.json() if response.content else {}
        raise AssertionError("到達しない")

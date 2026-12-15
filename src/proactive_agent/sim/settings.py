"""模擬の job の設定。環境変数から読む。キーや接続文字列は持たない（Managed Identity）。

必須:
- SIM_COSMOS_ENDPOINT、SIM_COSMOS_DATABASE  模擬のアカウント（主のアカウントとは別。21.11）
- AZURE_SERVICEBUS_ENDPOINT  `sim` キューのある Service Bus（azd の出力。ほかのアプリと同じ）
- SIM_INGEST_URL、SIM_INGEST_AUDIENCE  ingest の `/workplace` と、そのトークンの宛先
- SIM_CHAT_URL、SIM_CHAT_AUDIENCE  チャットアプリの `/sim/...` と、そのトークンの宛先
  （21.16 は、ingest とチャットで認証のアプリ登録を共有するかを決めていないので、別の変数にした）
- SIM_PERSONA_DEPLOYMENT  ペルソナの文面と判定のデプロイ名（エージェントとは別のデプロイ）
- SIM_OPENAI_ENDPOINT、または AZURE_FOUNDRY_OPENAI_ENDPOINT、または AZURE_FOUNDRY_ACCOUNT_NAME
任意:
- SIM_JUDGE_DEPLOYMENT（既定は SIM_PERSONA_DEPLOYMENT）、SIM_WAKE_QUEUE（既定 sim）
- SIM_PROJECT_ID、SIM_WORKPLACE_ID（既定 k2-door）、SIM_DAY_END（既定 18:00）
- AZURE_CLIENT_ID（job のユーザー割り当ての Managed Identity。DefaultAzureCredential が読む）
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import time
from urllib.parse import urlparse

from proactive_agent.sim.hours import SimHours


def _need(env: Mapping[str, str], key: str) -> str:
    try:
        return env[key]
    except KeyError as e:
        raise RuntimeError(f"環境変数 {key} がない") from e


def _clock(value: str) -> time:
    hour, minute = value.split(":")
    return time(int(hour), int(minute))


@dataclass(frozen=True)
class SimSettings:
    cosmos_endpoint: str
    cosmos_database: str
    servicebus_fqdn: str
    wake_queue: str
    ingest_url: str
    ingest_audience: str
    chat_url: str
    chat_audience: str
    project_id: str
    workplace_id: str
    openai_endpoint: str
    persona_deployment: str
    judge_deployment: str
    hours: SimHours

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> SimSettings:
        persona = _need(env, "SIM_PERSONA_DEPLOYMENT")
        endpoint = env.get("SIM_OPENAI_ENDPOINT") or env.get("AZURE_FOUNDRY_OPENAI_ENDPOINT")
        if not endpoint:
            endpoint = f"https://{_need(env, 'AZURE_FOUNDRY_ACCOUNT_NAME')}.openai.azure.com"
        return cls(
            cosmos_endpoint=_need(env, "SIM_COSMOS_ENDPOINT"),
            cosmos_database=_need(env, "SIM_COSMOS_DATABASE"),
            servicebus_fqdn=urlparse(_need(env, "AZURE_SERVICEBUS_ENDPOINT")).hostname or "",
            wake_queue=env.get("SIM_WAKE_QUEUE", "sim"),
            ingest_url=_need(env, "SIM_INGEST_URL"),
            ingest_audience=_need(env, "SIM_INGEST_AUDIENCE"),
            chat_url=_need(env, "SIM_CHAT_URL"),
            chat_audience=_need(env, "SIM_CHAT_AUDIENCE"),
            project_id=env.get("SIM_PROJECT_ID", "k2-door"),
            workplace_id=env.get("SIM_WORKPLACE_ID", "k2-door"),
            openai_endpoint=endpoint,
            persona_deployment=persona,
            judge_deployment=env.get("SIM_JUDGE_DEPLOYMENT") or persona,
            hours=SimHours(end=_clock(env.get("SIM_DAY_END", "18:00"))),
        )

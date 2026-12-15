"""設定。azd が保存する環境変数（infra の出力）から読む。キーや接続文字列は持たない。"""

from __future__ import annotations

import logging
import os
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlparse

from proactive_agent.sim_auth import sim_writer_principal_id

DEFAULT_AGENT_NAME = "proactive-agent"
INBOX_QUEUE = "inbox"
EVENTS_QUEUE = "events"
OUTBOX_QUEUE = "outbox"


@dataclass(frozen=True)
class Settings:
    foundry_project_endpoint: str
    agent_name: str
    blob_endpoint: str
    memory_container: str
    servicebus_fqdn: str

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> Settings:
        try:
            return cls(
                foundry_project_endpoint=env["AZURE_FOUNDRY_PROJECT_ENDPOINT"],
                agent_name=env.get("PROACTIVE_AGENT_NAME", DEFAULT_AGENT_NAME),
                blob_endpoint=env["AZURE_STORAGE_BLOB_ENDPOINT"],
                memory_container=env["AZURE_MEMORY_CONTAINER_NAME"],
                # azd の出力は https://<名前>.servicebus.windows.net:443/ の形。
                servicebus_fqdn=urlparse(env["AZURE_SERVICEBUS_ENDPOINT"]).hostname or "",
            )
        except KeyError as e:
            raise RuntimeError(f"環境変数 {e.args[0]} がない（azd の出力を渡す）") from e


def _servicebus_fqdn(env: Mapping[str, str]) -> str:
    # azd の出力は https://<名前>.servicebus.windows.net:443/ の形。
    return urlparse(_require(env, "AZURE_SERVICEBUS_ENDPOINT")).hostname or ""


def _require(env: Mapping[str, str], key: str) -> str:
    try:
        return env[key]
    except KeyError as e:
        raise RuntimeError(f"環境変数 {key} がない（azd の出力を渡す）") from e


@dataclass(frozen=True)
class CosmosSettings:
    endpoint: str
    database: str

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> CosmosSettings:
        return cls(
            _require(env, "AZURE_COSMOS_ENDPOINT"), _require(env, "AZURE_COSMOS_DATABASE_NAME")
        )


@dataclass(frozen=True)
class IngestSettings:
    servicebus_fqdn: str
    key_vault_endpoint: str
    port: int
    # 模擬の job のオブジェクト ID。なければ /workplace はどの要求も受けない（sim_auth.py）
    sim_writer_id: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> IngestSettings:
        return cls(
            _servicebus_fqdn(env),
            _require(env, "AZURE_KEY_VAULT_ENDPOINT"),
            int(env.get("PORT", "8080")),
            sim_writer_principal_id(env),
        )


@dataclass(frozen=True)
class DispatcherSettings:
    servicebus_fqdn: str
    cosmos: CosmosSettings

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> DispatcherSettings:
        return cls(_servicebus_fqdn(env), CosmosSettings.from_env(env))


@dataclass(frozen=True)
class ChatSettings:
    servicebus_fqdn: str
    cosmos: CosmosSettings
    port: int
    # 模擬の job のオブジェクト ID。なければ /sim/... はどの要求も受けない（sim_auth.py）
    sim_writer_id: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> ChatSettings:
        return cls(
            _servicebus_fqdn(env),
            CosmosSettings.from_env(env),
            int(env.get("PORT", "8080")),
            sim_writer_principal_id(env),
        )


@dataclass(frozen=True)
class TriageSettings:
    servicebus_fqdn: str
    cosmos: CosmosSettings
    blob_endpoint: str
    memory_container: str
    decisions_endpoint: str
    model_deployment: str

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> TriageSettings:
        return cls(
            _servicebus_fqdn(env),
            CosmosSettings.from_env(env),
            _require(env, "AZURE_STORAGE_BLOB_ENDPOINT"),
            _require(env, "AZURE_MEMORY_CONTAINER_NAME"),
            decisions_endpoint(env),
            _require(env, "AZURE_FOUNDRY_MODEL_DEPLOYMENT_NAME"),
        )


def decisions_endpoint(env: Mapping[str, str] = os.environ) -> str:
    """Decisions API の宛先。ローカルでは、アカウント名から `<名前>.openai.azure.com` を作る。"""
    explicit = env.get("AZURE_FOUNDRY_OPENAI_ENDPOINT")
    if explicit:
        return explicit
    return f"https://{_require(env, 'AZURE_FOUNDRY_ACCOUNT_NAME')}.openai.azure.com"


def configure_logging() -> None:
    """時刻つきの INFO ログにする。Azure SDK の HTTP ログは警告だけにする。"""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for noisy in ("azure", "httpx"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def load_azd_env() -> None:
    """ローカル実行用。`azd env get-values` の内容を環境変数に入れる（すでにある値は残す）。"""
    out = subprocess.run(
        ["azd", "env", "get-values"], check=True, capture_output=True, text=True
    ).stdout
    for line in out.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.startswith("AZURE_"):
            os.environ.setdefault(key, value.strip().strip('"'))

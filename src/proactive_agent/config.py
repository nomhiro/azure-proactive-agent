"""設定。azd が保存する環境変数（infra の出力）から読む。キーや接続文字列は持たない。"""

from __future__ import annotations

import logging
import os
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlparse

DEFAULT_AGENT_NAME = "proactive-agent"
INBOX_QUEUE = "inbox"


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

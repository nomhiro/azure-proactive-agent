"""GitHub webhook の署名の鍵を、乱数で作って Key Vault に書く。値は表示しない。

すでにあるときは何もしない（--rotate で作り直す。GitHub 側の webhook の secret も同じ値に
更新が要る）。実行する人に Key Vault Secrets Officer が要る（azd provision が付ける）。

使い方: uv run python scripts/set_webhook_secret.py [--rotate]
"""

from __future__ import annotations

import argparse
import os
import secrets

from azure.core.exceptions import ResourceNotFoundError
from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient

from proactive_agent.config import load_azd_env
from proactive_agent.gateway import GITHUB_SOURCE
from proactive_agent.registry import config_dir_from_env, load_config


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rotate", action="store_true")
    args = parser.parse_args()

    load_azd_env()
    name = load_config(config_dir_from_env()).sources.sources[GITHUB_SOURCE].secret_name
    client = SecretClient(os.environ["AZURE_KEY_VAULT_ENDPOINT"], DefaultAzureCredential())
    try:
        current = client.get_secret(name)
    except ResourceNotFoundError:
        current = None
    if current is not None and current.value and not args.rotate:
        print(f"skip（既にある）: {name} version={current.properties.version}")
        return
    created = client.set_secret(name, secrets.token_hex(32))
    print(f"書いた: {name} version={created.properties.version}")


if __name__ == "__main__":
    main()

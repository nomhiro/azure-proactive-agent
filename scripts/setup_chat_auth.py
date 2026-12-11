"""チャットアプリのサインインに使う Entra のアプリ登録を、作るか、あるものを整える（冪等）。

Microsoft Graph の Bicep 拡張は、個人の Microsoft アカウントではデプロイできない（Learn:
Graph Bicep の「個人アカウントの権限では Graph リソースをデプロイできない」）。このディレクトリの
開発者はゲスト（個人アカウント）なので、Bicep ではなくこのスクリプトで作る。

作るもの（クライアントシークレットは作らない）:
- アプリ登録 1つ（このディレクトリだけ。ID トークンの発行を有効にする）
- サービスプリンシパル 1つ（これがないとサインインできない）
- スコープ `chat.access`（API として公開）と、Azure CLI（04b07795-…）の事前承認。
  確認の script が `az account get-access-token` の bearer で API を呼ぶため。
  アクセストークンは v2（Easy Auth の issuer が /v2.0 のため）
- リダイレクト URI `<チャットアプリの URL>/.auth/login/aad/callback`

出力は `azd env set AZURE_CHAT_CLIENT_ID`。Bicep はこれを通してアプリ登録を参照する。
画面には個人の識別情報（メール、UPN、オブジェクト ID）を出さない。

使い方: uv run python scripts/setup_chat_auth.py [--url https://<チャットアプリ>]
URL を省くと、Container Apps の環境の既定ドメインとアプリ名（ca-chat-<トークン>）から決める。
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys

import httpx
from azure.identity import AzureCliCredential

from proactive_agent.config import load_azd_env

GRAPH = "https://graph.microsoft.com/v1.0"
DISPLAY_NAME = "proactive-agent-chat"
SCOPE_NAME = "chat.access"
# スコープの ID は固定にする（再実行しても同じスコープのまま。事前承認がこの ID を指す）。
SCOPE_ID = "b3f9a5c2-7d1e-4a86-9c0b-5e2d4f8a1b63"
AZURE_CLI_APP_ID = "04b07795-8ddb-461a-bbee-02f9e1bf7b46"
CALLBACK_PATH = "/.auth/login/aad/callback"


def say(message: str) -> None:
    print(message, flush=True)


def az(*args: str) -> str:
    executable = shutil.which("az") or "az"
    return subprocess.run(
        [executable, *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def chat_url() -> str:
    """azd の出力にあればそれ。なければ（初回の provision の前）、決まりから組み立てる。"""
    url = os.environ.get("AZURE_CHAT_URL")
    if url:
        return url.rstrip("/")
    worker = os.environ["AZURE_WORKER_APP_NAME"]  # ca-worker-<トークン>
    app_name = worker.replace("ca-worker-", "ca-chat-", 1)
    domain = az(
        "containerapp",
        "env",
        "show",
        "-g",
        os.environ["AZURE_RESOURCE_GROUP"],
        "-n",
        os.environ["AZURE_CONTAINER_APPS_ENVIRONMENT_NAME"],
        "--query",
        "properties.defaultDomain",
        "-o",
        "tsv",
    ).strip()
    return f"https://{app_name}.{domain}"


class Graph:
    def __init__(self) -> None:
        token = AzureCliCredential().get_token("https://graph.microsoft.com/.default").token
        self._http = httpx.Client(
            base_url=GRAPH, headers={"Authorization": f"Bearer {token}"}, timeout=60
        )

    def get(self, path: str, **params: str) -> dict:
        response = self._http.get(path, params=params)
        response.raise_for_status()
        return response.json()

    def send(self, method: str, path: str, body: dict) -> dict:
        response = self._http.request(method, path, json=body)
        if response.status_code >= 300:
            sys.exit(f"Graph {method} {path}: {response.status_code} {response.text[:400]}")
        return response.json() if response.content else {}


def find_application(graph: Graph) -> dict | None:
    known = os.environ.get("AZURE_CHAT_CLIENT_ID")
    if known:
        found = graph.get("/applications", **{"$filter": f"appId eq '{known}'"})["value"]
    else:
        found = graph.get("/applications", **{"$filter": f"displayName eq '{DISPLAY_NAME}'"})[
            "value"
        ]
    if len(found) > 1:
        sys.exit(
            f"{DISPLAY_NAME} という名前のアプリ登録が {len(found)} 件ある。1件にしてから再実行する"
        )
    return found[0] if found else None


def desired(app_id: str | None, redirect_uri: str) -> dict:
    body: dict = {
        "displayName": DISPLAY_NAME,
        "signInAudience": "AzureADMyOrg",
        "web": {
            "redirectUris": [redirect_uri],
            # ID トークンだけ（シークレットなしの implicit flow）。アクセストークンは無効のまま。
            "implicitGrantSettings": {
                "enableIdTokenIssuance": True,
                "enableAccessTokenIssuance": False,
            },
        },
        "api": {
            # Easy Auth の issuer は /v2.0 なので、v1 のトークン（sts.windows.net）は通らない。
            "requestedAccessTokenVersion": 2,
            "oauth2PermissionScopes": [
                {
                    "id": SCOPE_ID,
                    "value": SCOPE_NAME,
                    "type": "User",
                    "isEnabled": True,
                    "adminConsentDisplayName": "チャットアプリを使う",
                    "adminConsentDescription": "サインインしたユーザーとして API を呼ぶ。",
                    "userConsentDisplayName": "チャットアプリを使う",
                    "userConsentDescription": "あなたとして、チャットアプリの API を呼ぶ。",
                }
            ],
        },
    }
    if app_id:
        body["identifierUris"] = [f"api://{app_id}"]
        # スコープを作ったあとでないと事前承認できないので、app_id があるとき（2回目の PATCH）だけ。
        body["api"]["preAuthorizedApplications"] = [
            {"appId": AZURE_CLI_APP_ID, "delegatedPermissionIds": [SCOPE_ID]}
        ]
    return body


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", help="チャットアプリの URL（省くと決まりから組み立てる）")
    args = parser.parse_args()

    load_azd_env()
    url = (args.url or chat_url()).rstrip("/")
    redirect_uri = f"{url}{CALLBACK_PATH}"
    graph = Graph()

    app = find_application(graph)
    if app is None:
        app = graph.send("POST", "/applications", desired(None, redirect_uri))
        say(f"アプリ登録を作った: {app['appId']}")
    else:
        say(f"アプリ登録はある: {app['appId']}")
    app_id = app["appId"]
    # 2回目の PATCH で identifierUris と事前承認を入れる（1回目で作ったスコープを参照するため）。
    graph.send("PATCH", f"/applications/{app['id']}", desired(app_id, redirect_uri))
    say(f"リダイレクト URI: {redirect_uri}")
    say(f"スコープ: api://{app_id}/{SCOPE_NAME}（Azure CLI を事前承認）")

    sps = graph.get("/servicePrincipals", **{"$filter": f"appId eq '{app_id}'"})["value"]
    if not sps:
        graph.send("POST", "/servicePrincipals", {"appId": app_id})
        say("サービスプリンシパルを作った")
    else:
        say("サービスプリンシパルはある")

    subprocess.run(
        [shutil.which("azd") or "azd", "env", "set", "AZURE_CHAT_CLIENT_ID", app_id], check=True
    )
    say("azd env に AZURE_CHAT_CLIENT_ID を入れた。クライアントシークレットは作っていない")


if __name__ == "__main__":
    main()

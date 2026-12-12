"""GitHub App の作成と確認（設計書 20章）。scripts/github_app.py が呼ぶ。

GitHub App は2つ作る（12.4）。読み取り用は webhook つきで、読み取りの権限だけ。
書き込み用は webhook なしで、Issue と PR の書き込みだけ。作り方は GitHub の manifest flow で、
人がブラウザーで「作成」を押す。
manifest の変換の応答には秘密鍵と webhook の秘密が入る。それは Key Vault に直接書き、画面にも、
ログにも、ファイルにも出さない。出すのは名前、ID、長さだけ。
"""

from __future__ import annotations

import html
import json
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import yaml

from proactive_agent.gateway import SourceRegistry

AppKind = Literal["read", "write"]
API = "https://api.github.com"
MANIFEST_FORM_URL = "https://github.com/settings/apps/new"
# 2022-11-28 は 2028-03-10 まで使える。ヘッダーを省いたときの既定でもある。
API_VERSION = "2022-11-28"
APP_IDS_FILE = "github_apps.yaml"
DEFAULT_CALLBACK_PORT = 8787  # 運用コンソール（8765）と重ならない番号
CALLBACK_PATH = "/callback"

# 秘密鍵を置く secret の名前。2つ目の Key Vault（kva-）。worker だけが読める（13.2）
KEY_SECRET_NAMES: Mapping[AppKind, str] = {
    "read": "github-read-app-key",
    "write": "github-write-app-key",
}

# manifest の default_permissions。キーの名前は REST の installation token の permissions の名前
# （Dependabot alerts は vulnerability_alerts）を使った。manifest が同じ名前を受けるかは、GitHub の
# ドキュメントに明記がない（未確認。設計書 20.6）。作成の画面に出る権限の一覧で確かめる。
PERMISSIONS: Mapping[AppKind, Mapping[str, str]] = {
    "read": {
        "metadata": "read",
        "contents": "read",
        "pull_requests": "read",
        "issues": "read",
        "actions": "read",
        "checks": "read",
        "vulnerability_alerts": "read",
    },
    "write": {
        "metadata": "read",
        "issues": "write",
        "pull_requests": "write",
    },
}
DESCRIPTIONS: Mapping[AppKind, str] = {
    "read": "azure-proactive-agent のデモ。読み取りと webhook の受信だけ（書き込みの権限なし）",
    "write": "azure-proactive-agent のデモ。承認された Issue と PR への書き込みだけ",
}


class SecretWriter(Protocol):
    def set_secret(self, name: str, value: str) -> Any: ...


class SecretReader(Protocol):
    def get_secret(self, name: str) -> Any: ...


def describe_secret(name: str, value: str) -> str:
    """秘密の値を出さずに、書いたことだけを言う。"""
    return f"{name} ({len(value)} 文字)"


def webhook_events(sources: SourceRegistry, source: str = "github") -> list[str]:
    """ソース登録簿の type（com.github.issues.*）から、GitHub のイベント名を取り出す。"""
    names: list[str] = []
    for pattern in sources.sources[source].types:
        name = pattern.removeprefix(f"com.{source}.").split(".")[0]
        if name not in names:
            names.append(name)
    return names


def build_manifest(
    app: AppKind,
    *,
    owner: str,
    repo: str,
    ingest_url: str,
    events: list[str],
    redirect_url: str,
) -> dict[str, Any]:
    manifest: dict[str, Any] = {
        "name": f"proagent-{app}-{owner}"[:34],  # 名前は 34 文字まで、GitHub 全体で一意
        "url": f"https://github.com/{owner}/{repo}",
        "description": DESCRIPTIONS[app],
        "redirect_url": redirect_url,
        "public": False,  # 持ち主のアカウントだけがインストールできる
        "default_permissions": dict(PERMISSIONS[app]),
    }
    if app == "read":
        manifest["hook_attributes"] = {"url": f"{ingest_url.rstrip('/')}/github", "active": True}
        manifest["default_events"] = events
    return manifest


def manifest_page(manifest: dict[str, Any], state: str) -> str:
    """GitHub の manifest flow への、自動で送るフォーム。JavaScript が動かなければボタンを押す。"""
    action = f"{MANIFEST_FORM_URL}?state={state}"
    value = html.escape(json.dumps(manifest, ensure_ascii=False), quote=True)
    return f"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8">
<title>GitHub App の作成（{manifest["name"]}）</title></head>
<body>
<p>GitHub に manifest を送ります。自動で進まないときは、下のボタンを押してください。</p>
<form method="post" action="{html.escape(action, quote=True)}">
<input type="hidden" name="manifest" value="{value}">
<button type="submit">GitHub で App を作る</button>
</form>
<script>document.forms[0].submit();</script>
</body></html>
"""


def new_state() -> str:
    return secrets.token_urlsafe(24)


def callback_url(port: int) -> str:
    return f"http://localhost:{port}{CALLBACK_PATH}"


# ---- ローカルのサーバー（フォームを渡し、リダイレクトの code を受ける） ----


@dataclass
class CallbackResult:
    code: str | None = None
    error: str | None = None


def serve_once(
    page: str, state: str, port: int, *, timeout_seconds: float = 900.0
) -> CallbackResult:
    """/ でフォームを返し、/callback で code を1回だけ受けて止まる。state が違えば受けない。"""
    result = CallbackResult()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            url = urlparse(self.path)
            if url.path == "/":
                self._send(200, page)
            elif url.path == CALLBACK_PATH:
                query = parse_qs(url.query)
                if query.get("state") != [state]:
                    result.error = "state が合わない"
                    self._send(400, "state が合いません。やり直してください。")
                elif not query.get("code"):
                    result.error = "code がない"
                    self._send(400, "code がありません。")
                else:
                    result.code = query["code"][0]
                    self._send(200, "code を受け取りました。このタブは閉じてかまいません。")
            else:
                self._send(404, "not found")

        def _send(self, status: int, body: str) -> None:
            data = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:  # code を含む行を残さない
            return

    server = HTTPServer(("127.0.0.1", port), Handler)
    server.timeout = 1.0
    deadline = time.monotonic() + timeout_seconds
    try:
        while result.code is None and result.error is None and time.monotonic() < deadline:
            server.handle_request()
    finally:
        server.server_close()
    if result.code is None and result.error is None:
        result.error = "時間切れ"
    return result


# ---- 変換と保存 ----


@dataclass(frozen=True)
class AppIds:
    """秘密ではない識別子。config/github_apps.yaml に置いてよい。"""

    app_id: int
    slug: str
    client_id: str
    html_url: str
    owner: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "app_id": self.app_id,
            "slug": self.slug,
            "client_id": self.client_id,
            "html_url": self.html_url,
            "owner": self.owner,
        }


def _headers(token: str | None = None) -> dict[str, str]:
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": API_VERSION}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


class ConversionError(Exception):
    pass


def convert_manifest(client: httpx.Client, code: str) -> dict[str, Any]:
    """POST /app-manifests/{code}/conversions。認証は要らない。応答には秘密が入っている。"""
    response = client.post(f"{API}/app-manifests/{code}/conversions", headers=_headers())
    if response.status_code != 201:
        # 応答の本文は出さない（code の誤りか期限切れか、が分かれば足りる）
        raise ConversionError(f"変換に失敗した（HTTP {response.status_code}）")
    return response.json()


def store_conversion(
    app: AppKind,
    conversion: Mapping[str, Any],
    *,
    apps_vault: SecretWriter,
    webhook_vault: SecretWriter,
    webhook_secret_name: str,
    log: Callable[[str], None] = print,
) -> AppIds:
    """秘密鍵と webhook の秘密を Key Vault に直接書く。出すのは名前と長さだけ。"""
    pem = conversion.get("pem")
    if not isinstance(pem, str) or "PRIVATE KEY" not in pem:
        raise ConversionError("応答に秘密鍵（pem）がない")
    hook = conversion.get("webhook_secret")
    if app == "read" and (not isinstance(hook, str) or not hook):
        raise ConversionError("読み取り用の App の応答に webhook_secret がない")
    apps_vault.set_secret(KEY_SECRET_NAMES[app], pem)
    log(f"書いた（Key Vault kva-）: {describe_secret(KEY_SECRET_NAMES[app], pem)}")
    if app == "read":
        assert isinstance(hook, str)
        webhook_vault.set_secret(webhook_secret_name, hook)
        log(f"書いた（Key Vault kv-）: {describe_secret(webhook_secret_name, hook)}")
    return AppIds(
        app_id=int(conversion["id"]),
        slug=str(conversion["slug"]),
        client_id=str(conversion["client_id"]),
        html_url=str(conversion["html_url"]),
        owner=str(conversion["owner"]["login"]),
    )


def record_ids(path: Path, app: AppKind, ids: AppIds) -> None:
    """config/github_apps.yaml に識別子を書く（秘密ではない）。"""
    current = load_ids_file(path)
    current[app] = ids.as_dict()
    body = {"apps": {k: current[k] for k in ("read", "write") if k in current}}
    header = (
        "# GitHub App の識別子（設計書 20章）。秘密ではない。github_app.py convert が書く。\n"
        "# 秘密鍵は Key Vault（kva-）の github-read-app-key、github-write-app-key にある。\n"
    )
    path.write_text(
        header + yaml.safe_dump(body, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )


def load_ids_file(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return dict(loaded.get("apps") or {})


# ---- 確認 ----


def app_jwt(app_id: int | str, pem: str, *, now: float | None = None) -> str:
    """App として GitHub を呼ぶための JWT（RS256、10 分以内）。iss は App の ID。"""
    issued = int(now if now is not None else time.time())
    claims = {"iat": issued - 60, "exp": issued + 9 * 60, "iss": str(app_id)}
    return jwt.encode(claims, pem, algorithm="RS256")


def read_key(vault: SecretReader, app: AppKind) -> str:
    value = vault.get_secret(KEY_SECRET_NAMES[app]).value
    if not value:
        raise ConversionError(f"{KEY_SECRET_NAMES[app]} が空")
    return value


@dataclass
class CheckReport:
    lines: list[str]
    problems: list[str]


def check_app(
    client: httpx.Client, app: AppKind, app_id: int, pem: str, *, probe_write: bool = False
) -> CheckReport:
    """App の権限、インストール先、リポジトリを調べる。秘密は出さない。

    probe_write は、書き込みの権限つきの installation token を求めて、断られることを見る
    （読み取り用の App で使う。token は作られない。書き込みの呼び出しはしない）。
    """
    lines: list[str] = []
    problems: list[str] = []
    token = app_jwt(app_id, pem)
    me = client.get(f"{API}/app", headers=_headers(token))
    if me.status_code != 200:
        return CheckReport(
            lines, [f"GET /app が HTTP {me.status_code}（鍵と App の ID が合わない）"]
        )
    body = me.json()
    granted: dict[str, str] = body.get("permissions", {})
    lines.append(f"App: {body.get('slug')} (id={body.get('id')})")
    lines.append(f"権限: {json.dumps(granted, sort_keys=True)}")
    lines.append(f"イベント: {', '.join(body.get('events', [])) or '（なし）'}")
    expected = PERMISSIONS[app]
    missing = {k: v for k, v in expected.items() if granted.get(k) != v}
    extra_writes = sorted(k for k, v in granted.items() if v != "read" and expected.get(k) != v)
    if missing:
        problems.append(f"想定の権限が足りない・違う: {missing}")
    if extra_writes:
        problems.append(f"想定にない write（または admin）の権限がある: {extra_writes}")

    listed = client.get(
        f"{API}/app/installations", headers=_headers(token), params={"per_page": 100}
    )
    if listed.status_code != 200:
        problems.append(f"GET /app/installations が HTTP {listed.status_code}")
        return CheckReport(lines, problems)
    installations = listed.json()
    lines.append(f"インストール: {len(installations)} 件")
    for inst in installations:
        lines.append(
            f"- id={inst['id']} account={inst['account']['login']} "
            f"repository_selection={inst.get('repository_selection')}"
        )
        issued = client.post(
            f"{API}/app/installations/{inst['id']}/access_tokens", headers=_headers(token)
        )
        if issued.status_code != 201:
            problems.append(f"installation {inst['id']} の token が HTTP {issued.status_code}")
            continue
        repos = client.get(
            f"{API}/installation/repositories",
            headers=_headers(issued.json()["token"]),
            params={"per_page": 100},
        )
        names = sorted(r["full_name"] for r in repos.json().get("repositories", []))
        lines.append(f"  リポジトリ: {', '.join(names) or '（なし）'}")

    if probe_write and installations:
        attempt = client.post(
            f"{API}/app/installations/{installations[0]['id']}/access_tokens",
            headers=_headers(token),
            json={"permissions": {"issues": "write"}},
        )
        if attempt.status_code in (403, 422):
            lines.append(
                f"書き込みの token を求めた結果: HTTP {attempt.status_code}（断られた。想定どおり）"
            )
        else:
            problems.append(f"書き込みの token の要求が HTTP {attempt.status_code}（断られるはず）")
    return CheckReport(lines, problems)


# ---- webhook の配信履歴 ----


@dataclass(frozen=True)
class HookDelivery:
    """App の webhook の配信1件。本文（payload）は取らない。"""

    id: int
    guid: str
    delivered_at: str
    event: str
    action: str | None
    status_code: int
    status: str
    redelivery: bool


def list_hook_deliveries(
    client: httpx.Client, app_id: int | str, pem: str, *, limit: int = 30
) -> list[HookDelivery]:
    """GET /app/hook/deliveries。App の JWT で、新しい順に最大 limit 件。

    status_code は、Ingest が返した HTTP の状態。署名の検証が通れば 202（受付）、200（無視）、
    422（登録していない type）、通らなければ 401 になる。
    """
    response = client.get(
        f"{API}/app/hook/deliveries",
        headers=_headers(app_jwt(app_id, pem)),
        params={"per_page": min(limit, 100)},
    )
    if response.status_code != 200:
        raise ConversionError(f"GET /app/hook/deliveries が HTTP {response.status_code}")
    return [
        HookDelivery(
            id=d["id"],
            guid=d["guid"],
            delivered_at=d["delivered_at"],
            event=d["event"],
            action=d.get("action"),
            status_code=d["status_code"],
            status=d["status"],
            redelivery=bool(d.get("redelivery")),
        )
        for d in response.json()[:limit]
    ]


def redeliver(client: httpx.Client, app_id: int | str, pem: str, delivery_id: int) -> None:
    """POST /app/hook/deliveries/{id}/attempts。失敗した配信を、手動で再配信する。

    GitHub は失敗した配信を自動では再配信しない（15.7）。眠っていた Ingest が 10 秒で応答できずに
    失われた webhook は、これで取り戻す。"""
    response = client.post(
        f"{API}/app/hook/deliveries/{delivery_id}/attempts",
        headers=_headers(app_jwt(app_id, pem)),
    )
    if response.status_code != 202:
        raise ConversionError(f"再配信が HTTP {response.status_code}")

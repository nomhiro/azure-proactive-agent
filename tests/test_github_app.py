"""GitHub App の作成と確認（M7 の単位 A1、設計書 20章）。GitHub の代わりに MockTransport を使う。

守るのは2つ。manifest が設計の権限どおりであること。秘密（鍵、webhook の秘密）が、
Key Vault への書き込み以外のどこにも出ないこと。
"""

import html
import json
import re
import socket
import threading
import time
from pathlib import Path

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from fakes import REPO_ROOT
from proactive_agent import github_app as ga
from proactive_agent.registry import load_config

INGEST = "https://ingest.example.test"
PEM = "-----BEGIN RSA PRIVATE KEY-----\nSECRETKEYBODY\n-----END RSA PRIVATE KEY-----\n"
HOOK = "webhook-secret-value-0123456789"


def manifest(app: str) -> dict:
    sources = load_config(REPO_ROOT / "config").sources
    return ga.build_manifest(
        app,
        owner="nomhiro",
        repo="proactive-agent-demo",
        ingest_url=INGEST + "/",
        events=ga.webhook_events(sources),
        redirect_url=ga.callback_url(8765),
    )


# ---- manifest ----


def test_read_app_is_read_only_with_the_ingest_webhook_and_the_12_2_events():
    m = manifest("read")
    assert set(m["default_permissions"].values()) == {"read"}
    assert set(m["default_permissions"]) == {
        "metadata",
        "contents",
        "pull_requests",
        "issues",
        "actions",
        "checks",
        "vulnerability_alerts",
    }
    assert m["hook_attributes"] == {"url": f"{INGEST}/github", "active": True}
    assert m["default_events"] == [
        "issues",
        "pull_request",
        "pull_request_review",
        "issue_comment",
        "workflow_run",
        "dependabot_alert",
        "push",
    ]
    assert m["public"] is False and m["redirect_url"] == "http://localhost:8765/callback"


def test_write_app_writes_issues_and_pull_requests_only_and_has_no_webhook():
    m = manifest("write")
    assert m["default_permissions"] == {
        "metadata": "read",
        "issues": "write",
        "pull_requests": "write",
    }
    assert "hook_attributes" not in m and "default_events" not in m and m["public"] is False


def test_names_fit_githubs_limit_and_differ_per_app():
    names = {manifest("read")["name"], manifest("write")["name"]}
    assert len(names) == 2 and all(len(n) <= 34 for n in names)


def test_page_posts_the_manifest_to_github_with_the_state_and_survives_html_escaping():
    m = manifest("read")
    m["description"] = 'a "quoted" <b>&</b> 説明'
    page = ga.manifest_page(m, "st-ate")
    assert 'action="https://github.com/settings/apps/new?state=st-ate"' in page
    assert 'method="post"' in page and "document.forms[0].submit()" in page
    (raw,) = re.findall(r'name="manifest" value="([^"]*)"', page)
    assert json.loads(html.unescape(raw)) == m


# ---- ローカルの受け口 ----


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def serve_in_thread(state: str, port: int) -> tuple[threading.Thread, list[ga.CallbackResult]]:
    out: list[ga.CallbackResult] = []
    thread = threading.Thread(
        target=lambda: out.append(ga.serve_once("<form>", state, port, timeout_seconds=10))
    )
    thread.start()
    for _ in range(50):
        try:
            httpx.get(f"http://127.0.0.1:{port}/")
            break
        except httpx.ConnectError:
            time.sleep(0.1)
    return thread, out


def test_callback_server_gives_the_form_and_takes_the_code_once_with_the_right_state():
    port = free_port()
    thread, out = serve_in_thread("good", port)
    assert httpx.get(f"http://127.0.0.1:{port}/").text == "<form>"
    reply = httpx.get(f"http://127.0.0.1:{port}/callback?code=abc123&state=good")
    thread.join(5)
    assert reply.status_code == 200 and out[0].code == "abc123" and out[0].error is None


def test_callback_server_refuses_a_wrong_state_and_does_not_keep_the_code():
    port = free_port()
    thread, out = serve_in_thread("good", port)
    reply = httpx.get(f"http://127.0.0.1:{port}/callback?code=abc123&state=evil")
    thread.join(5)
    assert reply.status_code == 400 and out[0].code is None and out[0].error


# ---- 変換と保存 ----


class Vault:
    def __init__(self) -> None:
        self.secrets: dict[str, str] = {}

    def set_secret(self, name: str, value: str) -> None:
        self.secrets[name] = value


def conversion(**overrides) -> dict:
    return {
        "id": 123,
        "slug": "proagent-read-nomhiro",
        "client_id": "Iv1.abc",
        "client_secret": "client-secret-value",
        "html_url": "https://github.com/apps/proagent-read-nomhiro",
        "owner": {"login": "nomhiro"},
        "pem": PEM,
        "webhook_secret": HOOK,
        **overrides,
    }


def test_read_app_secrets_go_to_the_two_vaults_and_nothing_secret_is_logged():
    apps, hooks, lines = Vault(), Vault(), []

    ids = ga.store_conversion(
        "read",
        conversion(),
        apps_vault=apps,
        webhook_vault=hooks,
        webhook_secret_name="github-webhook-secret",
        log=lines.append,
    )

    assert apps.secrets == {"github-read-app-key": PEM}
    assert hooks.secrets == {"github-webhook-secret": HOOK}
    assert ids == ga.AppIds(123, "proagent-read-nomhiro", "Iv1.abc", ids.html_url, "nomhiro")
    shown = "\n".join(lines) + json.dumps(ids.as_dict())
    for secret in (PEM, "SECRETKEYBODY", HOOK, "client-secret-value"):
        assert secret not in shown
    assert f"github-read-app-key ({len(PEM)} 文字)" in shown


def test_write_app_stores_only_its_key():
    apps, hooks = Vault(), Vault()
    ga.store_conversion(
        "write",
        conversion(webhook_secret=None),
        apps_vault=apps,
        webhook_vault=hooks,
        webhook_secret_name="github-webhook-secret",
        log=lambda _: None,
    )
    assert list(apps.secrets) == ["github-write-app-key"] and hooks.secrets == {}


@pytest.mark.parametrize(
    ("app", "bad"),
    [("read", {"pem": None}), ("read", {"webhook_secret": ""}), ("write", {"pem": "x"})],
)
def test_a_response_without_the_secrets_writes_nothing_more_and_fails(app: str, bad: dict):
    apps, hooks = Vault(), Vault()
    with pytest.raises(ga.ConversionError):
        ga.store_conversion(
            app,
            conversion(**bad),
            apps_vault=apps,
            webhook_vault=hooks,
            webhook_secret_name="n",
            log=lambda _: None,
        )
    assert apps.secrets == {} and hooks.secrets == {}


def test_conversion_error_does_not_echo_the_response_body():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/app-manifests/CODE/conversions"
        assert "authorization" not in request.headers
        return httpx.Response(404, json={"message": "leaky-body-text"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ga.ConversionError) as caught:
            ga.convert_manifest(client, "CODE")
    assert "leaky" not in str(caught.value) and "404" in str(caught.value)


def test_ids_file_round_trips_and_holds_no_secret(tmp_path: Path):
    path = tmp_path / "github_apps.yaml"
    ids = ga.AppIds(1, "s", "c", "https://github.com/apps/s", "nomhiro")
    ga.record_ids(path, "write", ids)
    ga.record_ids(path, "read", ga.AppIds(2, "r", "c2", "https://github.com/apps/r", "nomhiro"))
    loaded = ga.load_ids_file(path)
    assert list(loaded) == ["read", "write"] and loaded["write"]["app_id"] == 1
    assert "PRIVATE KEY" not in path.read_text(encoding="utf-8")


def test_the_committed_ids_file_is_readable_and_secret_free():
    path = REPO_ROOT / "config" / ga.APP_IDS_FILE
    assert isinstance(ga.load_ids_file(path), dict)
    assert "PRIVATE KEY" not in path.read_text(encoding="utf-8")


# ---- 確認 ----


@pytest.fixture(scope="module")
def private_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ).decode()


def test_app_jwt_is_rs256_ten_minutes_at_most_and_issued_by_the_app(private_pem: str):
    token = ga.app_jwt(123, private_pem, now=1_000_000)
    public = serialization.load_pem_private_key(private_pem.encode(), None).public_key()
    claims = jwt.decode(token, public, algorithms=["RS256"], options={"verify_exp": False})
    assert claims["iss"] == "123" and claims["exp"] - claims["iat"] <= 10 * 60
    assert jwt.get_unverified_header(token)["alg"] == "RS256"


def github_double(
    permissions: dict, *, installs: int = 1, write_status: int = 422, token_status: int = 201
):
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append((request.method, path))
        assert request.headers["authorization"].startswith("Bearer ")
        if path == "/app":
            return httpx.Response(
                200,
                json={"id": 123, "slug": "s", "permissions": permissions, "events": ["issues"]},
            )
        if path == "/app/installations":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 7 + i,
                        "account": {"login": "nomhiro"},
                        "repository_selection": "selected",
                    }
                    for i in range(installs)
                ],
            )
        if path.endswith("/access_tokens"):
            if json.loads(request.content or b"{}").get("permissions"):
                return httpx.Response(write_status, json={"message": "no"})
            return httpx.Response(token_status, json={"token": "ghs_x"})
        if path == "/installation/repositories":
            return httpx.Response(
                200, json={"repositories": [{"full_name": "nomhiro/proactive-agent-demo"}]}
            )
        raise AssertionError(path)

    return httpx.MockTransport(handler), calls


def run_check(app: str, pem: str, transport, **kw) -> ga.CheckReport:
    with httpx.Client(transport=transport) as client:
        return ga.check_app(client, app, 123, pem, **kw)


def test_check_lists_installations_and_repositories_and_accepts_the_designed_permissions(
    private_pem: str,
):
    transport, _ = github_double(dict(ga.PERMISSIONS["read"]))
    report = run_check("read", private_pem, transport, probe_write=True)
    text = "\n".join(report.lines)
    assert report.problems == []
    assert "account=nomhiro" in text and "nomhiro/proactive-agent-demo" in text
    assert "HTTP 422" in text and "ghs_x" not in text


def test_check_flags_a_read_app_that_can_write(private_pem: str):
    transport, _ = github_double({**ga.PERMISSIONS["read"], "issues": "write"})
    report = run_check("read", private_pem, transport)
    assert any("write" in p for p in report.problems)


def test_check_flags_a_write_token_that_was_not_refused(private_pem: str):
    transport, _ = github_double(dict(ga.PERMISSIONS["read"]), write_status=201)
    report = run_check("read", private_pem, transport, probe_write=True)
    assert any("断られるはず" in p for p in report.problems)


def test_check_reports_a_key_that_does_not_match_the_app(private_pem: str):
    transport = httpx.MockTransport(lambda r: httpx.Response(401, json={"message": "Bad"}))
    report = run_check("write", private_pem, transport)
    assert report.problems and "401" in report.problems[0]


def test_hook_deliveries_are_read_with_the_app_jwt_and_carry_no_payload(private_pem: str):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(202, json={})
        return httpx.Response(
            200,
            json=[
                {
                    "id": 7,
                    "guid": "g-1",
                    "delivered_at": "2026-12-13T01:00:00Z",
                    "event": "push",
                    "action": None,
                    "status_code": 202,
                    "status": "OK",
                    "redelivery": False,
                    "request": {"payload": {"secret": "do-not-read"}},
                }
            ],
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        (d,) = ga.list_hook_deliveries(client, 123, private_pem, limit=5)
        ga.redeliver(client, 123, private_pem, d.id)
    assert (d.id, d.event, d.status_code) == (7, "push", 202) and "secret" not in repr(d)
    assert seen[0].headers["authorization"].startswith("Bearer eyJ")
    assert seen[0].url.params["per_page"] == "5"
    assert seen[1].url.path == "/app/hook/deliveries/7/attempts"

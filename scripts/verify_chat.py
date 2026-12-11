"""チャットアプリ（M4 の単位 b）を、Azure に対して確かめる（docs/design.md 17章）。

自分の Entra ID（az login）で、チャットアプリの API を bearer トークンで呼ぶ。トークンは
`az account get-access-token --scope api://<client ID>/chat.access` と同じ（Azure CLI を事前承認した
スコープ）。Cosmos DB と Service Bus の読み取りは scripts/verify_m4.py の Env を使う。
画面にはメール、UPN、オブジェクト ID を出さない（「一致した」とだけ出す）。

  edge      認証されていない要求の扱い。ブラウザー風の GET /（text/html）、API 風（json）、
            無効な bearer、偽の X-MS-CLIENT-PRINCIPAL 見出し（bearer なし、あり）
  post      bearer で、プロジェクト一覧、新しいスレッド（本文に偽の author と actor を入れる）、
            既存のエージェントのスレッドへの返信。chat の author と、エージェントの返事を見る
  retry     同じ message_id を3回送り、メッセージが1件、run が1回、返事が1件であることを見る
  origin    同じオリジンの POST（成功）と、別のオリジンの POST（403）
  status    chat、worker、dispatcher の replica 数

使い方: uv run python scripts/verify_chat.py post | tee <evidence>/post.txt
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime

import httpx
from verify_m4 import PROJECT, Env, describe_run, report, say, wait_for

SCOPE_NAME = "chat.access"
BROWSER = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml",
}
APP_REPLICAS = ("AZURE_CHAT_APP_NAME", "AZURE_WORKER_APP_NAME", "AZURE_DISPATCHER_APP_NAME")


class Chat:
    def __init__(self) -> None:
        self.url = os.environ["AZURE_CHAT_URL"].rstrip("/")
        self.client_id = os.environ["AZURE_CHAT_CLIENT_ID"]
        self.http = httpx.Client(base_url=self.url, timeout=180, follow_redirects=False)
        self._token: str | None = None

    def token(self) -> str:
        if self._token is None:
            # azure-identity の AzureCliCredential は scope を `--resource` に渡し、このスコープ
            # （api://<id>/chat.access）を解決できない。`--scope` を使う（az 2.88 で確認）。
            self._token = az(
                "account",
                "get-access-token",
                "--scope",
                f"api://{self.client_id}/{SCOPE_NAME}",
                "--query",
                "accessToken",
                "-o",
                "tsv",
            )
        return self._token

    def request(
        self, method: str, path: str, *, bearer: bool = True, headers: dict | None = None, **kw
    ) -> httpx.Response:
        merged = dict(headers or {})
        if bearer:
            merged["Authorization"] = f"Bearer {self.token()}"
        started = time.monotonic()
        response = self.http.request(method, path, headers=merged, **kw)
        say(f"  {method} {path} -> {response.status_code} ({time.monotonic() - started:.1f} 秒)")
        return response


def az(*args: str) -> str:
    executable = shutil.which("az") or "az"
    return subprocess.run(
        [executable, *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def signed_in_oid() -> str:
    """az が知っているサインイン中のユーザーの ID。画面には出さず、一致の確認にだけ使う。"""
    return az("ad", "signed-in-user", "show", "--query", "id", "-o", "tsv")


def show_replicas(env: Env) -> dict[str, int]:
    counts = {key: env.replicas(key) for key in APP_REPLICAS}
    say(
        "replica 数: "
        + str({k.removeprefix("AZURE_").removesuffix("_APP_NAME"): v for k, v in counts.items()})
    )
    return counts


# ---- edge ----


def refused(response: httpx.Response) -> bool:
    """アプリに届く前に拒まれた（401、403、またはサインインへの転送）。"""
    if response.status_code in (401, 403):
        return True
    return response.status_code in (
        302,
        303,
    ) and "login.microsoftonline.com" in response.headers.get("location", "")


def cmd_edge(chat: Chat, env: Env, args: argparse.Namespace) -> None:
    forged = {
        "X-MS-CLIENT-PRINCIPAL": "RkFLRQ==",
        "X-MS-CLIENT-PRINCIPAL-ID": "FORGED-00000000",
        "X-MS-CLIENT-PRINCIPAL-NAME": "FORGED",
    }
    say("認証なし（ブラウザー風）")
    browser = chat.request("GET", "/", bearer=False, headers=BROWSER)
    say(f"  Location: {browser.headers.get('location', '-')[:100]}")
    say("認証なし（ブラウザーの User-Agent で API を呼ぶ。画面の自動更新の fetch と同じ）")
    fetched = chat.request(
        "GET",
        "/api/me",
        bearer=False,
        headers=BROWSER | {"Accept": "*/*", "Sec-Fetch-Mode": "cors"},
    )
    say("認証なし（API 風。User-Agent はブラウザーではない）")
    api = chat.request("GET", "/api/me", bearer=False, headers={"Accept": "application/json"})
    say(f"  Location: {api.headers.get('location', '-')[:100]}")
    say("認証なしの POST")
    post = chat.request(
        "POST",
        f"/api/projects/{PROJECT}/messages",
        bearer=False,
        json={"message_id": f"cm-{uuid.uuid4()}", "text": "認証なし"},
    )
    say("無効な bearer")
    bad = chat.http.get("/api/me", headers={"Authorization": "Bearer not.a.token"})
    say(
        f"  GET /api/me -> {bad.status_code} "
        f"www-authenticate={bad.headers.get('www-authenticate', '-')[:80]}"
    )
    say("偽の X-MS-CLIENT-PRINCIPAL 見出しだけ（bearer なし）")
    forged_only = chat.request("GET", "/api/me", bearer=False, headers=forged)
    say("偽の見出し + 正しい bearer")
    forged_valid = chat.request("GET", "/api/me", headers=forged)
    if forged_valid.status_code == 200:
        say(f"  返ってきた id は FORGED ではない: {'FORGED' not in forged_valid.text}")
    report(
        {
            "認証なしのブラウザー風 GET / は Entra のサインインへ 302": browser.status_code == 302
            and "login.microsoftonline.com" in browser.headers.get("location", ""),
            "ブラウザーの User-Agent の fetch も、サインインへ 302（Location を追えない）": refused(
                fetched
            ),
            "認証なしの API 風の要求は、アプリに届かず拒まれる": refused(api),
            "認証なしの POST は拒まれ、chat にも書かれない": refused(post),
            "無効な bearer は 401": bad.status_code == 401,
            "偽の見出しだけでは入れない": refused(forged_only),
            "偽の見出しは bearer の本人を上書きしない": forged_valid.status_code == 200
            and "FORGED" not in forged_valid.text,
        }
    )


# ---- post ----


def wait_agent_message(chat: Chat, thread_id: str, row_ids: list[str], minutes: float = 3) -> float:
    """JSON の口に、エージェントの返事（outbox の行と同じ id）が現れるまでの秒数。"""
    started = time.monotonic()

    def seen() -> bool | None:
        threads = chat.http.get(
            f"/api/projects/{PROJECT}/channel", headers={"Authorization": f"Bearer {chat.token()}"}
        ).json()
        ids = {m["id"] for t in threads if t["id"] == thread_id for m in t["messages"]}
        return all(r in ids for r in row_ids) or None

    wait_for(seen, "JSON の口にエージェントの返事", minutes, every=2)
    return time.monotonic() - started


def check_stored_author(env: Env, message_id: str, my_oid: str) -> dict[str, bool]:
    stored = env.containers.chat.get_message(PROJECT, message_id)
    return {
        "chat のメッセージの author.kind は member": stored is not None
        and stored.author.kind == "member",
        "author.id はサインインした本人の oid と一致（偽の author は無視された）": stored
        is not None
        and stored.author.id == my_oid,
        "author.name は偽の名前ではない": stored is not None and "FORGED" not in stored.author.name,
    }


def post_and_follow(
    chat: Chat, env: Env, label: str, body: dict, my_oid: str, forged_headers: bool
) -> dict[str, bool]:
    posted_at = datetime.now(UTC)
    headers = (
        {
            "X-MS-CLIENT-PRINCIPAL-ID": "FORGED-00000000",
            "X-MS-CLIENT-PRINCIPAL-NAME": "FORGED",
        }
        if forged_headers
        else {}
    )
    response = chat.request("POST", f"/api/projects/{PROJECT}/messages", headers=headers, json=body)
    posted = response.json()
    message_id = body["message_id"]
    say(f"[{label}] 書き込み {response.status_code} created={posted.get('created')}")
    checks = {f"[{label}] POST は 200": response.status_code == 200}
    checks |= {f"[{label}] {k}": v for k, v in check_stored_author(env, message_id, my_oid).items()}
    run = env.wait_run(message_id)
    describe_run(run)
    say(
        f"[{label}] 書き込みから run の完了まで "
        f"{(run.finished_at - posted_at).total_seconds():.1f} 秒"
    )
    rows = env.wait_sent(run.outbox_ids) if run.outbox_ids else []
    seen_after = wait_agent_message(chat, posted["thread_id"], [r.id for r in rows]) if rows else 0
    say(
        f"[{label}] 書き込みからエージェントの返事が JSON の口に出るまで "
        f"{(datetime.now(UTC) - posted_at).total_seconds():.1f} 秒"
        f"（最後の待ち {seen_after:.1f} 秒）"
    )
    for row in rows:
        env.show_row(row)
    thread_key = rows[0].thread_key if rows else ""
    stored = env.containers.chat.get_message(PROJECT, message_id)
    checks |= {
        f"[{label}] run は completed で、この message_id のイベントを含む": run.status
        == "completed"
        and message_id in run.event_ids,
        f"[{label}] エージェントが投稿した": bool(rows),
        f"[{label}] 返事は同じスレッド": bool(rows)
        and stored is not None
        and thread_key
        == next(
            (
                t.key
                for t in env.containers.chat.recent_threads(PROJECT, 200)
                if t.id == stored.thread_id
            ),
            None,
        ),
    }
    return checks


def cmd_post(chat: Chat, env: Env, args: argparse.Namespace) -> None:
    my_oid = signed_in_oid()
    show_replicas(env)
    say("プロジェクト一覧と自分")
    projects = chat.request("GET", "/api/projects")
    me = chat.request("GET", "/api/me")
    me_matches = me.status_code == 200 and me.json()["id"] == my_oid
    say(
        f"  プロジェクト: {projects.json()}  /api/me の id はサインイン中の本人と一致: {me_matches}"
    )
    checks = {
        "プロジェクト一覧に verify-m4 と checkout-demo がある": all(
            p in projects.json() for p in ("verify-m4", "checkout-demo")
        ),
        "/api/me はサインイン中の本人（oid が一致）": me_matches,
    }

    if not args.no_new:
        say("新しいスレッド（本文に偽の author と actor を入れる）")
        new_body = {
            "message_id": f"cm-{uuid.uuid4()}",
            "text": args.text,
            "author": {"kind": "agent", "id": "agent", "name": "FORGED-agent"},
            "actor_id": "FORGED-actor",
        }
        checks |= post_and_follow(
            chat, env, "新しいスレッド", new_body, my_oid, forged_headers=True
        )

    say("エージェントが始めたスレッドへの返信")
    threads = chat.request("GET", f"/api/projects/{PROJECT}/channel").json()
    agent_threads = [t for t in threads if t["messages"] and t["messages"][0]["kind"] == "agent"]
    if args.reply_key:
        agent_threads = [t for t in agent_threads if t["key"] == args.reply_key]
    if not agent_threads:
        sys.exit("返信できるエージェントのスレッドがない（verify_m4.py wake を先に実行する）")
    target = agent_threads[0]
    say(f"  返信先: key={target['key']} メッセージ {len(target['messages'])} 件")
    reply_body = {
        "message_id": f"cm-{uuid.uuid4()}",
        "text": args.reply_text,
        "thread_id": target["id"],
    }
    checks |= post_and_follow(chat, env, "返信", reply_body, my_oid, forged_headers=False)
    report(checks)


# ---- retry ----


def cmd_retry(chat: Chat, env: Env, args: argparse.Namespace) -> None:
    message_id = f"cm-{uuid.uuid4()}"
    body = {"message_id": message_id, "text": args.text}
    started = datetime.now(UTC)
    responses = [
        chat.request("POST", f"/api/projects/{PROJECT}/messages", json=body) for _ in range(3)
    ]
    say(f"3 回送った: {[(r.status_code, r.json().get('created')) for r in responses]}")
    run = env.wait_run(message_id)
    describe_run(run)
    rows = env.wait_sent(run.outbox_ids) if run.outbox_ids else []
    say(f"余分な run が起きないことを見るため {args.settle_seconds} 秒待つ")
    time.sleep(args.settle_seconds)
    runs = env.runs_of_event(message_id)
    stored = env.containers.chat.get_message(PROJECT, message_id)
    members = [
        m
        for m in env.containers.chat.recent_messages(PROJECT, stored.thread_id, 100)
        if m.author.kind == "member"
    ]
    agents = [
        m
        for m in env.containers.chat.recent_messages(PROJECT, stored.thread_id, 100)
        if m.author.kind == "agent"
    ]
    say(
        f"run: {[r.id for r in runs]} / メンバーのメッセージ {len(members)} 件 / "
        f"エージェントの返事 {len(agents)} 件"
    )
    say(f"({(datetime.now(UTC) - started).total_seconds():.0f} 秒間の観察)")
    report(
        {
            "3 回とも 200（1 回目だけ created=true）": all(r.status_code == 200 for r in responses)
            and [r.json()["created"] for r in responses] == [True, False, False],
            "chat のメンバーのメッセージは 1 件": len(members) == 1,
            "この event_id の run は 1 回": len(runs) == 1,
            "エージェントの返事は 1 件": len(agents) == 1 and len(rows) == 1,
        }
    )


# ---- origin ----


def cmd_origin(chat: Chat, env: Env, args: argparse.Namespace) -> None:
    own = chat.request(
        "POST",
        f"/p/{PROJECT}/threads",
        headers={"Origin": chat.url},
        data={"message_id": f"cm-{uuid.uuid4()}", "text": "同じオリジンからのフォーム送信（確認）"},
    )
    evil = chat.request(
        "POST",
        f"/p/{PROJECT}/threads",
        headers={"Origin": "https://evil.example"},
        data={"message_id": f"cm-{uuid.uuid4()}", "text": "別のオリジンからのフォーム送信（確認）"},
    )
    report(
        {
            "同じオリジンの POST は 303 で受かる（Host が公開の FQDN と一致する）": own.status_code
            == 303,
            "別のオリジンの POST は 403": evil.status_code == 403,
        }
    )


def cmd_status(chat: Chat, env: Env, args: argparse.Namespace) -> None:
    counts = show_replicas(env)
    report({"chat、worker、dispatcher が 0 replica": not any(counts.values())})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["edge", "post", "retry", "origin", "status"])
    parser.add_argument(
        "--text", default="チャットアプリの確認です。いまの CI の状況を短く教えてください。"
    )
    parser.add_argument("--reply-text", default="続きの確認です。この件は誰が見ていますか。")
    parser.add_argument("--no-new", action="store_true", help="post: 新しいスレッドを省く")
    parser.add_argument("--reply-key", default="", help="post: 返信先のスレッドの key")
    parser.add_argument("--settle-seconds", type=int, default=150)
    args = parser.parse_args()
    env = Env()
    chat = Chat()
    try:
        {
            "edge": cmd_edge,
            "post": cmd_post,
            "retry": cmd_retry,
            "origin": cmd_origin,
            "status": cmd_status,
        }[args.command](chat, env, args)
    finally:
        env.sb.close()


if __name__ == "__main__":
    main()

"""M4（Outbox と専用チャット）の完了条件を、Azure に対して通しで確かめる（docs/design.md 17章）。

自分の Entra ID（az login）で Cosmos DB、Service Bus、Key Vault に入る。待つ時間が長いので、
出力を `tee` でファイルに残す。

  wake      確認用プロジェクト verify-m4 の inbox に kind=source のイベントを直接送り、
            エージェントの通知が chat にスレッドとして届くことを見る（完了条件 1）。
            --ingest を付けると Ingest 経由（署名つきの webhook と Triage を通る。
            担当があるのは VERIFY_PROJECT=checkout-demo のときだけ）
  related   同じ話題の続報を送り、エージェントが同じ thread_key を選ぶかを見る。
            選ぶかはモデルしだいなので、結果を出すだけで NG にはしない（完了条件 2）
  reply     メンバーの書き込みを chat に書き（チャットアプリと同じ手順）、inbox に member_message を
            送って、エージェントが同じスレッドに返事することを見る（完了条件 3）
  dispatch  合成した outbox の行を直接作って dispatcher に配信させる。DISPATCH_FAULTS を付けた
            dispatcher で、再試行と落ちたあとの再配信が1回だけ届くことを見る（完了条件 4）
  resend    すでに処理した event_id のイベントを、別の MessageId でもう一度 inbox に送る（再配信の
            代わり）。エージェントが呼ばれず、配信の依頼だけが送り直され、dispatcher が sent の行を
            飛ばすことを見る
  status    outbox の行とチャットのスレッドを一覧する
  cleanup   このスクリプトの実行でエージェントが作ったフォローアップを取り消す

使い方: uv run python scripts/verify_m4.py wake | tee <evidence>/wake.txt
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx
from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient
from azure.servicebus import ServiceBusClient, ServiceBusMessage

from proactive_agent.chat import Author, thread_id_for
from proactive_agent.config import (
    INBOX_QUEUE,
    CosmosSettings,
    Settings,
    configure_logging,
    load_azd_env,
)
from proactive_agent.console.samples import BY_KEY
from proactive_agent.events import InboxEvent
from proactive_agent.gateway import GITHUB_SOURCE, event_key_for, sign
from proactive_agent.inbox_scheduler import ServiceBusInboxScheduler
from proactive_agent.ingest_app import KeyVaultSecret
from proactive_agent.outbox import (
    OutboxMessage,
    RunReceipt,
    ServiceBusDispatchQueue,
    message_id_for,
    receipt_id_for,
)
from proactive_agent.registry import config_dir_from_env, load_config
from proactive_agent.store import Containers, RunRecord
from proactive_agent.timer_service import TimerService
from proactive_agent.triage import inbox_event_id

# 確認用のプロジェクト。charter.md に連絡する時間帯の制約がない（demo/memory/contoso/verify-m4）。
# checkout-demo の charter は「平日の 9 時から 19 時」だけ連絡してよいので、時間外のエージェントは
# 投稿しない（17章）。環境変数 VERIFY_PROJECT=checkout-demo で、Ingest と Triage の経路を通せる。
PROJECT = os.environ.get("VERIFY_PROJECT", "verify-m4")
TENANT = "contoso"
MARKER = "verify-m4"
MEMBER = Author(kind="member", id="verify-m4", name="verify_m4（確認用）")


def say(message: str) -> None:
    print(f"{datetime.now(UTC):%H:%M:%S}Z {message}", flush=True)


def wait_for[T](check: Callable[[], T | None], what: str, minutes: float, every: float = 10) -> T:
    deadline = time.monotonic() + minutes * 60
    while True:
        found = check()
        if found:
            return found
        if time.monotonic() > deadline:
            sys.exit(f"{what} が {minutes} 分で揃わなかった")
        time.sleep(every)


class Env:
    def __init__(self) -> None:
        load_azd_env()
        self.credential = DefaultAzureCredential()
        self.containers = Containers(CosmosSettings.from_env(), self.credential)
        self.settings = Settings.from_env()
        self.sb = ServiceBusClient(self.settings.servicebus_fqdn, self.credential)

    # ---- 見る ----

    def replicas(self, app_env_key: str) -> int:
        az = shutil.which("az") or "az"
        out = subprocess.run(
            [
                az,
                "containerapp",
                "replica",
                "list",
                "-g",
                os.environ["AZURE_RESOURCE_GROUP"],
                "-n",
                os.environ[app_env_key],
                "-o",
                "json",
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        return len(json.loads(out))

    def runs_of_event(self, event_id: str) -> list[RunRecord]:
        return self.containers.runs.for_event_id_prefix(PROJECT, event_id)

    def outbox_rows(self, ids: list[str]) -> list[OutboxMessage]:
        rows = [self.containers.outbox.get(PROJECT, i) for i in ids]
        return [r for r in rows if r is not None]

    def thread_keys(self) -> dict[str, str]:
        """thread_id -> key（このプロジェクトの全スレッド）。"""
        return {t.id: t.key for t in self.containers.chat.recent_threads(PROJECT, 200)}

    def show_row(self, row: OutboxMessage) -> None:
        say(
            f"  outbox {row.id} thread={row.thread_key} status={row.status} "
            f"attempts={row.attempts} sent_at={row.sent_at} last_error={row.last_error!r}"
        )
        say(f"    本文: {row.text[:200]!r}")

    def show_thread(self, key: str) -> None:
        for m in self.containers.chat.recent_messages(PROJECT, thread_id_for(PROJECT, key), 50):
            say(f"  chat[{key}] {m.created_at:%H:%M:%S} {m.author.kind}:{m.author.name} id={m.id}")

    # ---- 送る ----

    def send_ci_failed(self, note: str, sample_key: str = "ci-failed") -> str:
        """Ingest に署名つきで送る（GitHub と同じ経路）。inbox の event_id を返す。"""
        config = load_config(config_dir_from_env())
        secret = KeyVaultSecret(
            SecretClient(os.environ["AZURE_KEY_VAULT_ENDPOINT"], self.credential),
            config.sources.sources[GITHUB_SOURCE].secret_name,
        )
        sample = BY_KEY[sample_key]
        payload = sample.build(sample.repo)
        if sample_key == "ci-failed":
            # 続報として別のコミットで落ちたことにする（同じリポジトリ、同じブランチ）
            payload["workflow_run"]["head_sha"] = uuid.uuid4().hex + uuid.uuid4().hex[:8]
            payload["workflow_run"]["name"] = f"build-and-test {note}"
        elif sample_key == "p0-issue":
            payload["issue"]["body"] += f" {note}"
        body = json.dumps(payload, ensure_ascii=False).encode()
        delivery = f"{MARKER}-{uuid.uuid4().hex[:12]}"
        with httpx.Client(timeout=120) as http:
            response = http.post(
                f"{os.environ['AZURE_INGEST_URL'].rstrip('/')}/github",
                content=body,
                headers={
                    "Content-Type": "application/json",
                    "X-GitHub-Event": sample.event_name,
                    "X-GitHub-Delivery": delivery,
                    "X-Hub-Signature-256": sign(secret(), body),
                },
            )
        say(f"Ingest に送った {delivery}: {response.status_code}")
        if response.status_code != 202:
            sys.exit(f"Ingest が 202 を返さない: {response.status_code} {response.text}")
        return inbox_event_id(event_key_for(GITHUB_SOURCE, delivery), PROJECT)

    def send_source_event(self, text: str) -> str:
        """Ingest と Triage を通さず、kind=source のイベントを inbox に直接入れる。"""
        event = InboxEvent(
            event_id=str(uuid.uuid4()),
            tenant_id=TENANT,
            project_id=PROJECT,
            kind="source",
            source="verify_m4",
            received_at=datetime.now(UTC),
            text=text,
        )
        message = ServiceBusMessage(
            event.model_dump_json(exclude_none=True),
            message_id=event.event_id,
            session_id=PROJECT,
            content_type="application/json",
        )
        with self.sb.get_queue_sender(INBOX_QUEUE) as sender:
            sender.send_messages(message)
        say(f"inbox に送った kind=source event_id={event.event_id}")
        return event.event_id

    def send_member_message(self, thread_key: str, text: str) -> str:
        """チャットアプリと同じ手順。chat に書き、その ID を event_id にして inbox へ送る。"""
        message_id = f"cm-{uuid.uuid4()}"
        at = datetime.now(UTC)
        self.containers.chat.add_message(
            PROJECT, thread_key, message_id=message_id, author=MEMBER, text=text, at=at
        )
        event = InboxEvent(
            event_id=message_id,
            tenant_id=TENANT,
            project_id=PROJECT,
            kind="member_message",
            actor_id=MEMBER.id,
            source="verify_m4",
            received_at=at,
            text=text,
            thread_key=thread_key,
        )
        message = ServiceBusMessage(
            event.model_dump_json(exclude_none=True),
            message_id=event.event_id,
            session_id=PROJECT,
            content_type="application/json",
        )
        with self.sb.get_queue_sender(INBOX_QUEUE) as sender:
            sender.send_messages(message)
        return message_id

    def wait_run(self, event_id: str, minutes: float = 12) -> RunRecord:
        def done() -> RunRecord | None:
            runs = [r for r in self.runs_of_event(event_id) if r.status == "completed"]
            return runs[-1] if runs else None

        return wait_for(done, f"event {event_id[:12]} の run", minutes)

    def wait_sent(self, ids: list[str], minutes: float = 8) -> list[OutboxMessage]:
        def sent() -> list[OutboxMessage] | None:
            rows = self.outbox_rows(ids)
            return rows if len(rows) == len(ids) and all(r.status == "sent" for r in rows) else None

        return wait_for(sent, "配信（status=sent）", minutes, every=5)


def describe_run(run: RunRecord) -> None:
    finished = f"{run.finished_at:%H:%M:%S}" if run.finished_at else "-"
    say(
        f"run {run.id} {run.status} started={run.started_at:%H:%M:%S} finished={finished} "
        f"round_trips={run.round_trips} tools={run.tool_names} outbox={run.outbox_ids}"
    )
    say(f"最終応答（記録用。メンバーには出ない）: {(run.final_text or '')[:300]!r}")


# ---- wake / related ----


def send_wake(env: Env, args: argparse.Namespace) -> str:
    if args.ingest:
        return env.send_ci_failed(args.note, args.sample)
    return env.send_source_event(
        "GitHub: workflow_run completed. contoso/checkout-web の build-and-test が main ブランチで"
        f"失敗した（コミット {uuid.uuid4().hex[:7]}、テスト 3 件が落ちた）。{args.note}"
    )


def cmd_wake(env: Env, args: argparse.Namespace) -> None:
    say(f"dispatcher の replica 数（開始時）: {env.replicas('AZURE_DISPATCHER_APP_NAME')}")
    started = datetime.now(UTC)
    before = env.thread_keys()
    event_id = send_wake(env, args)
    run = env.wait_run(event_id)
    describe_run(run)
    rows = env.wait_sent(run.outbox_ids) if run.outbox_ids else []
    say(
        "チャットに届くまで: run の終わりから "
        f"{(datetime.now(UTC) - run.finished_at).total_seconds():.1f} 秒"
    )
    for row in rows:
        env.show_row(row)
        env.show_thread(row.thread_key)
    after = env.thread_keys()
    checks = {
        "run が completed で、投稿が1件以上 outbox に書かれた": bool(run.outbox_ids),
        "すべて status=sent で attempts=1": bool(rows) and all(r.attempts == 1 for r in rows),
        "チャットのスレッドに、エージェントのメッセージが入った": bool(rows)
        and all(
            any(
                m.id == r.id and m.author.kind == "agent"
                for m in env.containers.chat.recent_messages(
                    PROJECT, thread_id_for(PROJECT, r.thread_key), 50
                )
            )
            for r in rows
        ),
    }
    say(f"スレッド（前 {len(before)}、後 {len(after)}）: {sorted(after.values())}")
    say(f"開始時刻 {started:%H:%M:%S}Z。timers: {[t.id for t in active_followups(env, started)]}")
    report(checks)


def cmd_related(env: Env, args: argparse.Namespace) -> None:
    """直前の wake と同じ話題の続報。エージェントが同じ thread_key を選ぶか（モデルしだい）。"""
    before_keys = set(env.thread_keys().values())
    event_id = send_wake(env, args)
    run = env.wait_run(event_id)
    describe_run(run)
    rows = env.wait_sent(run.outbox_ids) if run.outbox_ids else []
    for row in rows:
        env.show_row(row)
    used = {r.thread_key for r in rows}
    reused = used & before_keys
    say(f"使った thread_key: {sorted(used)}。すでにあった key: {sorted(before_keys)}")
    say(f"続報は既存のスレッドに返った: {'はい' if reused else 'いいえ（新しいスレッド）'}")
    say(f"list_threads を呼んだ: {'list_threads' in run.tool_names}")
    report({"投稿が届いた（status=sent）": bool(rows)}, informational=True)


# ---- resend ----


def cmd_resend(env: Env, args: argparse.Namespace) -> None:
    """処理済みのイベントを、別の MessageId で送り直す。inbox の重複検出（窓 1 時間）を越えて、
    worker の受領証による抑止を確かめる。"""
    runs_before = env.runs_of_event(args.event_id)
    receipt = env.containers.outbox.receipts_for(PROJECT, [args.event_id])
    if not receipt:
        sys.exit(f"event {args.event_id} の受領証がない（処理済みのイベントを指定する）")
    outbox_ids = receipt[0].outbox_ids
    before = env.outbox_rows(outbox_ids)
    say(
        f"送り直す前: run {[r.id for r in runs_before]}、"
        f"outbox {[(r.id, r.status, r.attempts) for r in before]}"
    )
    event = InboxEvent(
        event_id=args.event_id,
        tenant_id=TENANT,
        project_id=PROJECT,
        kind="source",
        source="verify_m4",
        received_at=datetime.now(UTC),
        text="resend（受領証の確認用。エージェントには渡らないはず）",
    )
    message = ServiceBusMessage(
        event.model_dump_json(exclude_none=True),
        message_id=f"{args.event_id}-resend-{uuid.uuid4().hex[:6]}",
        session_id=PROJECT,
        content_type="application/json",
    )
    with env.sb.get_queue_sender(INBOX_QUEUE) as sender:
        sender.send_messages(message)
    say(f"inbox に送り直した（MessageId は別）。event_id={args.event_id}")

    wait = args.settle_seconds
    say(f"worker と dispatcher が起きて処理する時間として {wait} 秒待つ")
    time.sleep(wait)
    runs_after = env.runs_of_event(args.event_id)
    after = env.outbox_rows(outbox_ids)
    messages = [
        m
        for row in after
        for m in env.containers.chat.recent_messages(
            PROJECT, thread_id_for(PROJECT, row.thread_key), 200
        )
        if m.id == row.id
    ]
    say(
        f"送り直したあと: run {[r.id for r in runs_after]}、"
        f"outbox {[(r.id, r.status, r.attempts) for r in after]}"
    )
    say(f"チャットにある該当メッセージ: {len(messages)} 件")
    report(
        {
            "run が増えていない（エージェントは呼ばれていない）": len(runs_after)
            == len(runs_before),
            "outbox の行の attempts が増えていない（dispatcher は sent の行を飛ばした）": [
                r.attempts for r in after
            ]
            == [r.attempts for r in before],
            "チャットのメッセージは行ごとに 1 件": len(messages) == len(after),
        }
    )


# ---- reply ----


def cmd_reply(env: Env, args: argparse.Namespace) -> None:
    thread_key = f"m-{uuid.uuid4().hex[:8]}"
    say(f"メンバーとして thread_key={thread_key} に書く")
    # 先にエージェントの前置きがあるスレッドにはしない。最初のメッセージがスレッドを作る。
    message_id = env.send_member_message(thread_key, args.text)
    run = env.wait_run(message_id)
    describe_run(run)
    rows = env.wait_sent(run.outbox_ids) if run.outbox_ids else []
    for row in rows:
        env.show_row(row)
    env.show_thread(thread_key)
    messages = env.containers.chat.recent_messages(PROJECT, thread_id_for(PROJECT, thread_key), 50)
    agent_replies = [m for m in messages if m.author.kind == "agent"]
    checks = {
        "エージェントが返事を投稿した": bool(rows),
        "返事は同じ thread_key": bool(rows) and {r.thread_key for r in rows} == {thread_key},
        "スレッドにメンバー1件とエージェントの返事が入った": len(messages) >= 2
        and bool(agent_replies),
        "プロンプトに履歴を入れた run（round_trips の有無は問わない）が completed": run.status
        == "completed",
    }
    report(checks)


# ---- dispatch（合成した行で dispatcher を確かめる） ----


def cmd_dispatch(env: Env, args: argparse.Namespace) -> None:
    run_id = f"verify-{uuid.uuid4().hex[:10]}"
    event_id = f"{run_id}-event"
    now = datetime.now(UTC)
    row = OutboxMessage(
        id=message_id_for(run_id, 1),
        tenant_id=TENANT,
        project_id=PROJECT,
        run_id=run_id,
        seq=1,
        channel="chat",
        thread_key=args.thread_key,
        text=f"{MARKER} 配信の確認: {args.label}（{run_id}）",
        created_at=now,
    )
    receipt = RunReceipt(
        id=receipt_id_for(run_id),
        project_id=PROJECT,
        run_id=run_id,
        event_ids=[event_id],
        outbox_ids=[row.id],
        created_at=now,
    )
    env.containers.outbox.commit_run([row], receipt)
    say(f"合成した行を書いた（worker と同じ commit_run）: {row.id}。dispatcher を起こす依頼を送る")
    requested_at = datetime.now(UTC)
    ServiceBusDispatchQueue(env.sb).enqueue(PROJECT, [row.id])
    final = env.wait_sent([row.id], args.timeout_minutes)[0]
    env.show_row(final)
    messages = [
        m
        for m in env.containers.chat.recent_messages(
            PROJECT, thread_id_for(PROJECT, args.thread_key), 200
        )
        if m.id == row.id
    ]
    say(f"依頼から sent まで {(final.sent_at - requested_at).total_seconds():.1f} 秒")
    say(f"チャットにある同じ id のメッセージ: {len(messages)} 件")
    checks = {
        f"status=sent、attempts={args.expect_attempts}": final.attempts == args.expect_attempts,
        "チャットのメッセージは1件": len(messages) == 1,
    }
    report(checks)


# ---- status / cleanup ----


def active_followups(env: Env, since: datetime) -> list:
    return [
        t
        for t in env.containers.timers.list_for_project(PROJECT, "followup")
        if t.status == "active" and t.created_at >= since
    ]


def cmd_status(env: Env, args: argparse.Namespace) -> None:
    say(
        f"dispatcher replicas={env.replicas('AZURE_DISPATCHER_APP_NAME')} "
        f"worker replicas={env.replicas('AZURE_WORKER_APP_NAME')}"
    )
    for row in env.containers.outbox.recent(args.limit):
        env.show_row(row)
    for thread in env.containers.chat.recent_threads(PROJECT, args.limit):
        say(f"thread {thread.key} title={thread.title!r} last={thread.last_message_at:%H:%M:%S}")
        env.show_thread(thread.key)
    for t in env.containers.timers.list_for_project(PROJECT, "followup"):
        say(
            f"followup {t.id} status={t.status} created={t.created_at:%H:%M:%S} "
            f"note={t.note[:60]!r}"
        )


def cmd_cleanup(env: Env, args: argparse.Namespace) -> None:
    since = datetime.now(UTC) - timedelta(hours=args.hours)
    timers = TimerService(env.containers.timers, ServiceBusInboxScheduler(env.sb))
    for t in active_followups(env, since):
        timers.cancel_followup(PROJECT, t.id)
        say(f"フォローアップ {t.id} を取り消した（note={t.note[:60]!r}）")
    say(f"active なフォローアップの残り: {[t.id for t in active_followups(env, since)]}")


def report(checks: dict[str, bool], informational: bool = False) -> None:
    for name, ok in checks.items():
        say(f"{'OK' if ok else 'NG'} {name}")
    if not informational and not all(checks.values()):
        sys.exit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "command", choices=["wake", "related", "reply", "dispatch", "resend", "status", "cleanup"]
    )
    parser.add_argument("--note", default="", help="wake / related: workflow の名前に足す印")
    parser.add_argument("--ingest", action="store_true", help="wake / related: Ingest 経由で送る")
    parser.add_argument("--sample", default="ci-failed", help="wake / related: 送る雛形")
    parser.add_argument("--text", default="いまの CI の状況を、短く教えてください。")
    parser.add_argument("--thread-key", default="verify-m4-dispatch")
    parser.add_argument("--label", default="")
    parser.add_argument("--event-id", default="", help="resend: 処理済みのイベントの event_id")
    parser.add_argument("--settle-seconds", type=int, default=150, help="resend: 処理を待つ秒数")
    parser.add_argument("--expect-attempts", type=int, default=1)
    parser.add_argument("--timeout-minutes", type=float, default=8)
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument(
        "--hours", type=float, default=3, help="cleanup: 何時間前からのものを対象にするか"
    )
    args = parser.parse_args()
    configure_logging()
    env = Env()
    try:
        {
            "wake": cmd_wake,
            "related": cmd_related,
            "reply": cmd_reply,
            "dispatch": cmd_dispatch,
            "resend": cmd_resend,
            "status": cmd_status,
            "cleanup": cmd_cleanup,
        }[args.command](env, args)
    finally:
        env.sb.close()


if __name__ == "__main__":
    main()

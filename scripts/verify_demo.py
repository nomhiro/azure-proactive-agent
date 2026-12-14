"""プロジェクト demo（本物の GitHub）の動作確認の補助（M7 の単位 A2、設計書 20章）。

verify_m5.py は verify-m5 と模擬の GitHub に固定されている。これは demo 用で、Azure 側の状態を見る
（判断ログ、run、承認待ち、チャットのスレッド）のと、メンバーの依頼と承認のイベントを送る。
GitHub 側の状態（Issue、コメント、担当者）は gh で見る。人の ID（oid）は、先頭の数文字も出さない。

  decisions   判断ログ（Triage が何を決めたか）。--since-minutes で絞る
  runs        demo の run（往復の回数、使ったツール、状態）
  waiting     承認待ちの Suspension と、その call の引数
  thread      チャットのスレッド（--key）
  ask         メンバーの依頼（member_message）を送り、run が終わるまで待つ
  approve     本人（az login）が承認か却下を押したことにして、承認のイベントを送る
  logs        worker のログ（動いている replica から）

使い方: uv run python scripts/verify_demo.py runs --since-minutes 30
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta

from azure.identity import DefaultAzureCredential
from azure.servicebus import ServiceBusClient, ServiceBusMessage

from proactive_agent.chat import Author, thread_id_for
from proactive_agent.config import (
    INBOX_QUEUE,
    CosmosSettings,
    Settings,
    configure_logging,
    load_azd_env,
)
from proactive_agent.events import InboxEvent
from proactive_agent.identity import signed_in_oid
from proactive_agent.store import Containers

PROJECT = "demo"
TENANT = "contoso"
MEMBER = Author(kind="member", id="verify-demo", name="verify_demo（確認用）")


def say(message: str) -> None:
    print(f"{datetime.now(UTC):%H:%M:%S}Z {message}", flush=True)


def since(args: argparse.Namespace) -> datetime:
    return datetime.now(UTC) - timedelta(minutes=args.since_minutes)


def cmd_decisions(containers: Containers, args: argparse.Namespace) -> None:
    cutoff = since(args)
    found = [d for d in containers.decisions.recent(300) if d.decided_at >= cutoff]
    for d in sorted(found, key=lambda d: d.decided_at):
        say(
            f"{d.decided_at:%H:%M:%S} project={d.project_id} {d.event_type} subject={d.subject} "
            f"-> {d.decision} by={d.decided_by} rule={d.rule_id} status={d.status} "
            f"reason={d.reason[:90]!r}"
        )
    say(f"{len(found)} 件（{args.since_minutes} 分以内）")


def cmd_runs(containers: Containers, args: argparse.Namespace) -> None:
    cutoff = since(args)
    runs = [r for r in containers.runs.recent(300) if r.project_id == PROJECT]
    runs = [r for r in runs if r.started_at >= cutoff]
    for r in sorted(runs, key=lambda r: r.started_at):
        finished = f"{r.finished_at:%H:%M:%S}" if r.finished_at else "-"
        say(
            f"run {r.id} {r.status} {r.started_at:%H:%M:%S}-{finished} "
            f"round_trips={r.round_trips} tools={r.tool_names} events={len(r.event_ids)}"
        )
        if args.verbose and r.final_text:
            say(f"  final: {r.final_text[:400]!r}")
    say(f"{len(runs)} 件（{args.since_minutes} 分以内）")


def cmd_waiting(containers: Containers, args: argparse.Namespace) -> None:
    for s in containers.outbox.waiting_suspensions(PROJECT):
        say(f"suspension {s.id} status={s.status} expires={s.expires_at:%m-%d %H:%M}Z")
        for c in s.calls:
            say(
                f"  call {c.call_id} {c.tool} status={c.status} thread={c.thread_key} "
                f"args={c.arguments[:300]}"
            )


def cmd_thread(containers: Containers, args: argparse.Namespace) -> None:
    thread_id = thread_id_for(PROJECT, args.key)
    for m in containers.chat.recent_messages(PROJECT, thread_id, 50):
        card = " [承認カード]" if m.approval else ""
        say(f"chat[{args.key}] {m.created_at:%H:%M:%S} {m.author.kind}{card}")
        print(f"    {m.text[:600]!r}")


def cmd_recent(containers: Containers, args: argparse.Namespace) -> None:
    """--project の、--since-minutes 以内に書き込みのあったスレッドと、その間のメッセージ。"""
    project = args.project or PROJECT
    start = since(args)
    for t in containers.chat.recent_threads(project, 30):
        if t.last_message_at < start:
            break
        say(f"thread[{project}/{t.key}] {t.title!r}")
        for m in containers.chat.recent_messages(project, t.id, 50):
            if m.created_at < start:
                continue
            card = " [承認カード]" if m.approval else ""
            print(f"  {m.created_at:%H:%M:%S} {m.author.kind}{card}")
            print(f"    {m.text[:1500]!r}")


def send_inbox(sb: ServiceBusClient, event: InboxEvent) -> None:
    message = ServiceBusMessage(
        event.model_dump_json(exclude_none=True),
        message_id=event.event_id,
        session_id=PROJECT,
        content_type="application/json",
    )
    with sb.get_queue_sender(INBOX_QUEUE) as sender:
        sender.send_messages(message)


def wait_receipt(containers: Containers, event_id: str, minutes: float) -> bool:
    deadline = time.monotonic() + minutes * 60
    while time.monotonic() < deadline:
        if containers.outbox.receipts_for(PROJECT, [event_id]):
            return True
        time.sleep(6)
    return False


def cmd_ask(containers: Containers, sb: ServiceBusClient, args: argparse.Namespace) -> None:
    thread_key = args.thread_key or f"a2-{uuid.uuid4().hex[:8]}"
    message_id = f"cm-{uuid.uuid4()}"
    at = datetime.now(UTC)
    containers.chat.add_message(
        PROJECT, thread_key, message_id=message_id, author=MEMBER, text=args.text, at=at
    )
    send_inbox(
        sb,
        InboxEvent(
            event_id=message_id,
            tenant_id=TENANT,
            project_id=PROJECT,
            kind="member_message",
            actor_id=MEMBER.id,
            source="verify_demo",
            received_at=at,
            text=args.text,
            thread_key=thread_key,
        ),
    )
    say(f"依頼を送った event_id={message_id} thread_key={thread_key}")
    ok = wait_receipt(containers, message_id, args.minutes)
    say(f"受領証 {'あり' if ok else 'なし（待ちきれなかった）'}")
    if not ok:
        sys.exit(1)


def cmd_approve(containers: Containers, sb: ServiceBusClient, args: argparse.Namespace) -> None:
    event_id = args.event_id or f"ap-{uuid.uuid4()}"
    event = InboxEvent(
        event_id=event_id,
        tenant_id=TENANT,
        project_id=PROJECT,
        kind="approval_result",
        actor_id=signed_in_oid(DefaultAzureCredential()),
        source="verify_demo",
        received_at=datetime.now(UTC),
        suspension_id=args.suspension_id,
        call_id=args.call_id,
        decision=args.decision,
    )
    # 同じ event_id の再送は、別の MessageId で送って、Service Bus の重複検出を通す
    message_id = f"{event_id}-{uuid.uuid4().hex[:6]}" if args.resend else event_id
    message = ServiceBusMessage(
        event.model_dump_json(exclude_none=True),
        message_id=message_id,
        session_id=PROJECT,
        content_type="application/json",
    )
    with sb.get_queue_sender(INBOX_QUEUE) as sender:
        sender.send_messages(message)
    say(f"{args.decision} を送った event_id={event_id} message_id={message_id}")
    if args.wait:
        ok = wait_receipt(containers, event_id, args.minutes)
        say(f"受領証 {'あり' if ok else 'なし'}")
        if not ok:
            sys.exit(1)


def cmd_logs(containers: Containers, args: argparse.Namespace) -> None:
    out = subprocess.run(
        [shutil.which("az") or "az", "containerapp", "logs", "show"]
        + ["-g", os.environ["AZURE_RESOURCE_GROUP"], "-n", os.environ["AZURE_WORKER_APP_NAME"]]
        + ["--type", "console", "--tail", str(args.tail), "--format", "text"],
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8", errors="replace")
    lines = [ln for ln in out.replace("\r", "").split("\n") if ln and args.grep in ln]
    print("\n".join(lines))
    say(f"{len(lines)} 行（条件 {args.grep!r}）")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "command",
        choices=["decisions", "runs", "waiting", "thread", "recent", "ask", "approve", "logs"],
    )
    parser.add_argument("--since-minutes", type=int, default=60)
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--key", default="")
    parser.add_argument("--project", default="", help="recent: プロジェクト（既定は demo）")
    parser.add_argument("--text", default="")
    parser.add_argument("--thread-key", default="")
    parser.add_argument("--suspension-id", default="")
    parser.add_argument("--call-id", default="")
    parser.add_argument("--decision", choices=["approve", "reject"], default="approve")
    parser.add_argument("--event-id", default="")
    parser.add_argument("--resend", action="store_true", help="別の MessageId で同じ event を送る")
    parser.add_argument("--wait", action="store_true", help="approve: 受領証まで待つ")
    parser.add_argument("--minutes", type=float, default=10)
    parser.add_argument("--tail", type=int, default=300)
    parser.add_argument("--grep", default="")
    args = parser.parse_args()
    configure_logging()
    load_azd_env()
    credential = DefaultAzureCredential()
    containers = Containers(CosmosSettings.from_env(), credential)
    sb = ServiceBusClient(Settings.from_env().servicebus_fqdn, credential)
    try:
        if args.command in ("ask", "approve"):
            {"ask": cmd_ask, "approve": cmd_approve}[args.command](containers, sb, args)
        else:
            {
                "decisions": cmd_decisions,
                "runs": cmd_runs,
                "waiting": cmd_waiting,
                "thread": cmd_thread,
                "recent": cmd_recent,
                "logs": cmd_logs,
            }[args.command](containers, args)
    finally:
        sb.close()


if __name__ == "__main__":
    main()

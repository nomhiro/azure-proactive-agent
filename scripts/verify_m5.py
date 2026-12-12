"""M5（承認の流れ）の完了条件を、Azure に対して通しで確かめる（docs/design.md 18章）。

自分の Entra ID（az login）で Cosmos DB と Service Bus に入る。確認用プロジェクト verify-m5 の
担当 repo（config/assignments.yaml）の PR について、メンバーの依頼から承認までを通す。
承認は本物の経路と同じ inbox の approval_result で、actor_id は az login の本人の oid
（実行のたびに引く。画面には先頭の数文字だけ）。メンバー表の付け外しは scripts/members.py。
待つ時間が長いので、出力を `tee` でファイルに残す。

  request   メンバーの依頼（member_message）を送り、承認待ち（Suspension）と承認カードが
            できること、模擬の GitHub（github_sim）がまだ空のことを見る
  approve   本人が承認（--decision approve）か却下（reject）を押したことにする。
            --expect で期待する結果を選ぶ
              denied-missing-role / denied-not-member
                          拒否が記録され、スレッドに知らせが出て、call は pending のまま、
                          エージェントは呼ばれず、github_sim は増えない
              executed    github_sim に call_id の1件、call は approved、エージェントが同じ
                          スレッドに結果を書く
              rejected    実行されず、call は rejected、エージェントが却下を受けて返事する
              ignored     何も起きない（call が pending でない、または処理済みの event）
            --resend は、同じ event_id を別の MessageId で送り直す（再配信の代わり）
  console   本物のコンソール（console/__main__.py の build_console と FastAPI のルート）で承認する。
            画面の「承認」ボタンと同じ POST /approve を通る
  logs      worker のログ（Log Analytics）から、承認の関所の行を取り出す
  status    承認待ち、github_sim、メンバー表の人数、replica 数を出す
  cleanup   この確認でエージェントが作ったフォローアップを取り消す

使い方: uv run python scripts/verify_m5.py request | tee <evidence>/request.txt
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
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from azure.identity import DefaultAzureCredential
from azure.servicebus import ServiceBusClient, ServiceBusMessage
from fastapi.testclient import TestClient

from proactive_agent.approvals import Suspension, mask_actor
from proactive_agent.chat import Author, thread_id_for
from proactive_agent.config import (
    INBOX_QUEUE,
    CosmosSettings,
    Settings,
    configure_logging,
    load_azd_env,
)
from proactive_agent.console.__main__ import build_console
from proactive_agent.console.app import create_app
from proactive_agent.events import InboxEvent
from proactive_agent.identity import signed_in_oid
from proactive_agent.inbox_scheduler import ServiceBusInboxScheduler
from proactive_agent.outbox import OutboxMessage
from proactive_agent.store import Containers, RunRecord
from proactive_agent.timer_service import TimerService

PROJECT = "verify-m5"
TENANT = "contoso"
REPO = "contoso/verify-m5-app"
MEMBER = Author(kind="member", id="verify-m5", name="verify_m5（確認用）")


def say(message: str) -> None:
    print(f"{datetime.now(UTC):%H:%M:%S}Z {message}", flush=True)


def wait_for[T](check: Callable[[], T | None], what: str, minutes: float, every: float = 8) -> T:
    deadline = time.monotonic() + minutes * 60
    while True:
        found = check()
        if found:
            return found
        if time.monotonic() > deadline:
            sys.exit(f"{what} が {minutes} 分で揃わなかった")
        time.sleep(every)


def report(checks: dict[str, bool]) -> None:
    for name, ok in checks.items():
        say(f"{'OK' if ok else 'NG'} {name}")
    if not all(checks.values()):
        sys.exit(1)


@dataclass(frozen=True)
class Snapshot:
    """承認を押す前の状態。押したあとと比べて、何も起きなかったこと、1件だけ起きたことを見る。"""

    sim_ids: frozenset[str]
    outbox_ids: frozenset[str]
    run_ids: frozenset[str]
    suspension: Suspension | None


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
            [az, "containerapp", "replica", "list", "-g", os.environ["AZURE_RESOURCE_GROUP"]]
            + ["-n", os.environ[app_env_key], "-o", "json"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        return len(json.loads(out))

    def sim_ids(self) -> frozenset[str]:
        return frozenset(r["id"] for r in self.containers.github.rows(REPO))

    def project_outbox(self) -> list[OutboxMessage]:
        return [m for m in self.containers.outbox.recent(500) if m.project_id == PROJECT]

    def project_runs(self) -> list[RunRecord]:
        return [r for r in self.containers.runs.recent(500) if r.project_id == PROJECT]

    def runs_of_event(self, event_id: str) -> list[RunRecord]:
        return self.containers.runs.for_event_id_prefix(PROJECT, event_id)

    def suspension(self, suspension_id: str) -> Suspension | None:
        return self.containers.outbox.get_suspension(PROJECT, suspension_id)

    def latest_waiting(self) -> Suspension:
        waiting = [
            s
            for s in self.containers.outbox.waiting_suspensions(PROJECT)
            if any(c.status == "pending" for c in s.calls)
        ]
        if not waiting:
            sys.exit("承認待ちがない（先に request を実行する）")
        return waiting[-1]

    def snapshot(self, suspension_id: str | None = None) -> Snapshot:
        return Snapshot(
            self.sim_ids(),
            frozenset(m.id for m in self.project_outbox()),
            frozenset(r.id for r in self.project_runs()),
            self.suspension(suspension_id) if suspension_id else None,
        )

    def show_suspension(self, s: Suspension) -> None:
        say(
            f"suspension {s.id} status={s.status} response={s.response_id[:16]}… "
            f"expires={s.expires_at:%m-%d %H:%M}Z ready_outputs={len(s.ready_outputs)}"
        )
        for c in s.calls:
            denials = [(d.reason, mask_actor(d.actor_id), d.event_id) for d in c.denials]
            say(
                f"  call {c.call_id} {c.tool} status={c.status} role={c.approver_role} "
                f"thread={c.thread_key} "
                f"decided_by={mask_actor(c.decided_by) if c.decided_by else '-'} "
                f"denials={denials}"
            )
            say(f"    arguments: {c.arguments[:300]}")

    def show_thread(self, key: str) -> None:
        for m in self.containers.chat.recent_messages(PROJECT, thread_id_for(PROJECT, key), 50):
            card = " [承認カード]" if m.approval else ""
            say(f"  chat[{key}] {m.created_at:%H:%M:%S} {m.author.kind}{card} id={m.id}")
            say(f"      {m.text[:240]!r}")

    # ---- 送る ----

    def send_inbox(self, event: InboxEvent, message_id: str | None = None) -> None:
        message = ServiceBusMessage(
            event.model_dump_json(exclude_none=True),
            message_id=message_id or event.event_id,
            session_id=PROJECT,
            content_type="application/json",
        )
        with self.sb.get_queue_sender(INBOX_QUEUE) as sender:
            sender.send_messages(message)

    def send_member_message(self, thread_key: str, text: str) -> str:
        """チャットアプリと同じ手順。chat に書き、その ID を event_id にして inbox へ送る。"""
        message_id = f"cm-{uuid.uuid4()}"
        at = datetime.now(UTC)
        self.containers.chat.add_message(
            PROJECT, thread_key, message_id=message_id, author=MEMBER, text=text, at=at
        )
        self.send_inbox(
            InboxEvent(
                event_id=message_id,
                tenant_id=TENANT,
                project_id=PROJECT,
                kind="member_message",
                actor_id=MEMBER.id,
                source="verify_m5",
                received_at=at,
                text=text,
                thread_key=thread_key,
            )
        )
        return message_id

    def approval_event(self, suspension_id: str, call_id: str, decision: str) -> InboxEvent:
        return InboxEvent(
            event_id=f"ap-{uuid.uuid4()}",
            tenant_id=TENANT,
            project_id=PROJECT,
            kind="approval_result",
            actor_id=signed_in_oid(self.credential),
            source="verify_m5",
            received_at=datetime.now(UTC),
            suspension_id=suspension_id,
            call_id=call_id,
            decision=decision,  # type: ignore[arg-type]
        )

    # ---- 待つ ----

    def wait_run(self, event_id: str, minutes: float = 12) -> RunRecord:
        def done() -> RunRecord | None:
            runs = [
                r for r in self.runs_of_event(event_id) if r.status in ("completed", "suspended")
            ]
            return runs[-1] if runs else None

        return wait_for(done, f"event {event_id[:12]} の run", minutes)

    def wait_receipt(self, event_id: str, minutes: float = 10):
        def found():
            receipts = self.containers.outbox.receipts_for(PROJECT, [event_id])
            return receipts[0] if receipts else None

        return wait_for(found, f"event {event_id[:12]} の受領証", minutes)

    def wait_sent(self, ids: list[str], minutes: float = 8) -> list[OutboxMessage]:
        def sent() -> list[OutboxMessage] | None:
            rows = [self.containers.outbox.get(PROJECT, i) for i in ids]
            ok = all(r is not None and r.status == "sent" for r in rows)
            return [r for r in rows if r is not None] if ok else None

        return wait_for(sent, "配信（status=sent）", minutes, every=5) if ids else []


def describe_run(run: RunRecord) -> None:
    finished = f"{run.finished_at:%H:%M:%S}" if run.finished_at else "-"
    say(
        f"run {run.id} {run.status} started={run.started_at:%H:%M:%S} finished={finished} "
        f"round_trips={run.round_trips} tools={run.tool_names} outbox={run.outbox_ids}"
    )
    say(f"最終応答（記録用。メンバーには出ない）: {(run.final_text or '')[:300]!r}")


# ---- request ----


def cmd_request(env: Env, args: argparse.Namespace) -> None:
    thread_key = args.thread_key or f"m5-{uuid.uuid4().hex[:8]}"
    before = env.snapshot()
    say(
        f"worker replicas={env.replicas('AZURE_WORKER_APP_NAME')} dispatcher replicas="
        f"{env.replicas('AZURE_DISPATCHER_APP_NAME')}（開始時）"
    )
    say(f"メンバーとして thread_key={thread_key} に書く。github_sim は {len(before.sim_ids)} 件")
    event_id = env.send_member_message(thread_key, args.text)
    run = env.wait_run(event_id)
    describe_run(run)
    rows = env.wait_sent(run.outbox_ids)
    for row in rows:
        say(
            f"  outbox {row.id} thread={row.thread_key} status={row.status} attempts={row.attempts}"
            f" approval={'あり' if row.approval else 'なし'}"
        )
    env.show_thread(thread_key)
    waiting = [s for s in env.containers.outbox.waiting_suspensions(PROJECT) if s.run_id == run.id]
    for s in waiting:
        env.show_suspension(s)
    cards = [r for r in rows if r.approval is not None]
    card_messages = [env.containers.chat.get_message(PROJECT, r.id) for r in cards]
    checks = {
        "run が suspended で終わった": run.status == "suspended",
        "Suspension が1件、waiting で、call は pending": len(waiting) == 1
        and all(c.status == "pending" for c in waiting[0].calls),
        "承認カードのメッセージが outbox から sent になった": bool(cards),
        "チャットのメッセージが approval を持つ（カードとして描ける）": bool(card_messages)
        and all(m is not None and m.approval is not None for m in card_messages),
        "カードの引数は、保存した引数と同じ（repo、番号、本文の全文）": bool(waiting)
        and bool(cards)
        and all(
            json.loads(c.arguments)["repo"] == card.approval.repo
            and json.loads(c.arguments)["number"] == card.approval.number
            and json.loads(c.arguments).get("body") == card.approval.body
            for s in waiting
            for c, card in zip(s.calls, cards, strict=False)
        ),
        "github_sim は増えていない": env.sim_ids() == before.sim_ids,
    }
    say(
        f"suspension_id={waiting[0].id if waiting else '-'} "
        f"call_id={waiting[0].calls[0].call_id if waiting else '-'}"
    )
    report(checks)


# ---- approve ----


def cmd_approve(env: Env, args: argparse.Namespace) -> None:
    target = env.suspension(args.suspension_id) if args.suspension_id else env.latest_waiting()
    if target is None:
        sys.exit("その suspension がない")
    call_id = args.call_id or target.calls[0].call_id
    before = env.snapshot(target.id)
    if args.event_id:
        event = env.approval_event(target.id, call_id, args.decision).model_copy(
            update={"event_id": args.event_id}
        )
    else:
        event = env.approval_event(target.id, call_id, args.decision)
    message_id = f"{event.event_id}-resend-{uuid.uuid4().hex[:6]}" if args.resend else None
    say(
        f"本人（{mask_actor(event.actor_id or '')}）が {args.decision} を押す: "
        f"event_id={event.event_id} message_id={message_id or event.event_id} "
        f"suspension={target.id} call={call_id}。期待={args.expect}"
    )
    env.show_suspension(target)
    env.send_inbox(event, message_id)
    verify_outcome(
        env, args.expect, event, target.id, call_id, before, args.settle_seconds, args.resend
    )


def verify_outcome(
    env: Env,
    expect: str,
    event: InboxEvent,
    suspension_id: str,
    call_id: str,
    before: Snapshot,
    settle_seconds: int,
    resend: bool = False,
) -> None:
    thread_key = next(c.thread_key for c in before.suspension.calls if c.call_id == call_id)
    if expect.startswith("denied"):
        reason = expect.removeprefix("denied-").replace("-", "_")

        def denied() -> Suspension | None:
            s = env.suspension(suspension_id)
            call = s.call(call_id) if s else None
            return s if call and any(d.event_id == event.event_id for d in call.denials) else None

        wait_for(denied, "拒否の記録", 10)
        receipt = env.wait_receipt(event.event_id)
        rows = env.wait_sent(receipt.outbox_ids)
        s = env.suspension(suspension_id)
        assert s is not None
        env.show_suspension(s)
        env.show_thread(thread_key)
        call = s.call(call_id)
        assert call is not None
        denial = next(d for d in call.denials if d.event_id == event.event_id)
        checks = {
            f"拒否が記録された（理由 {reason}）": denial.reason == reason,
            "call は pending のまま、Suspension は waiting": call.status == "pending"
            and s.status == "waiting",
            "スレッドに拒否の知らせが届いた（sent）": bool(rows)
            and any("承認できません" in r.text for r in rows),
            "エージェントは呼ばれていない（この event の run がない）": env.runs_of_event(
                event.event_id
            )
            == [],
            "github_sim は増えていない": env.sim_ids() == before.sim_ids,
        }
    elif expect in ("executed", "rejected"):
        run = env.wait_run(event.event_id)
        describe_run(run)
        rows = env.wait_sent(run.outbox_ids)
        s = env.suspension(suspension_id)
        assert s is not None
        env.show_suspension(s)
        env.show_thread(thread_key)
        call = s.call(call_id)
        assert call is not None
        added = env.sim_ids() - before.sim_ids
        replies = [r for r in rows if r.thread_key == thread_key and r.approval is None]
        for r in replies:
            say(f"  エージェントの返事（スレッド {r.thread_key}）: {r.text[:200]!r}")
        if expect == "executed":
            checks = {
                "github_sim にこの call_id の1件が増えた": added == {call_id},
                "call は approved、決めたのは押した本人": call.status == "approved"
                and call.decided_by == event.actor_id,
                "Suspension は resumed": s.status == "resumed",
                "エージェントが同じスレッドに結果を書いた（sent）": bool(replies),
                "再開した run は completed": run.status == "completed",
            }
        else:
            checks = {
                "実行されていない（github_sim は増えていない）": not added,
                "call は rejected": call.status == "rejected",
                "エージェントが同じスレッドに却下を受けて返事した（sent）": bool(replies),
                "再開した run は completed": run.status == "completed",
            }
    elif expect == "ignored":
        if resend:
            # 受領証はすでにある。worker が起きて送り直しを処理する時間として、決めた秒数だけ待つ
            say(f"同じ event の再送。worker が処理する時間として {settle_seconds} 秒待つ")
            time.sleep(settle_seconds)
        else:
            receipt = env.wait_receipt(event.event_id, minutes=settle_seconds / 60)
            say(f"受領証 {receipt.id} outbox_ids={receipt.outbox_ids}")
        after = env.snapshot(suspension_id)
        s = after.suspension
        assert s is not None and before.suspension is not None
        env.show_suspension(s)
        checks = {
            "github_sim は増えていない": after.sim_ids == before.sim_ids,
            "Suspension の call の状態が変わっていない": [(c.status, c.decided_by) for c in s.calls]
            == [(c.status, c.decided_by) for c in before.suspension.calls],
            "エージェントは呼ばれていない（新しい run がない）": after.run_ids == before.run_ids,
            "投稿が増えていない（outbox の行が同じ）": after.outbox_ids == before.outbox_ids,
        }
    else:
        sys.exit(f"--expect {expect!r} は知らない")
    say("worker のログで確かめる行は、`logs --grep " + event.event_id + "` で取れる")
    report(checks)


# ---- console ----


def cmd_console(env: Env, args: argparse.Namespace) -> None:
    """本物のコンソール（build_console）を FastAPI の TestClient で動かし、画面の承認ボタンと同じ
    POST /approve を通す。送るのも actor_id を引くのも、コンソールのコードそのもの。"""
    target = env.suspension(args.suspension_id) if args.suspension_id else env.latest_waiting()
    if target is None:
        sys.exit("その suspension がない")
    call_id = args.call_id or target.calls[0].call_id
    before = env.snapshot(target.id)
    console = build_console(env.credential, env.sb)
    client = TestClient(create_app(console), base_url="http://127.0.0.1:8765")
    page = client.get("/")
    listed = target.id in page.text and call_id in page.text
    say(f"コンソールの一覧（GET /）に承認待ちが出る: {listed}（HTTP {page.status_code}）")
    response = client.post(
        "/approve",
        data={
            "project_id": PROJECT,
            "suspension_id": target.id,
            "call_id": call_id,
            "decision": args.decision,
        },
        follow_redirects=False,
        headers={"Host": "127.0.0.1:8765"},
    )
    say(f"POST /approve -> HTTP {response.status_code}")
    (decided,) = console.decided
    say(f"コンソールが送った approval_result: event_id={decided.event_id} {decided.decision}")
    event = InboxEvent(
        event_id=decided.event_id,
        tenant_id=TENANT,
        project_id=PROJECT,
        kind="approval_result",
        actor_id=signed_in_oid(env.credential),
        source="console",
        received_at=datetime.now(UTC),
        suspension_id=target.id,
        call_id=call_id,
        decision=args.decision,
    )
    verify_outcome(env, args.expect, event, target.id, call_id, before, args.settle_seconds)
    if not listed or response.status_code != 303:
        sys.exit(1)


# ---- logs / status / cleanup ----


def _az(*args: str) -> str:
    """az の出力を文字列にする。Windows の az は UTF-8 でなく、ロケールの文字コードで出す。"""
    out = subprocess.run(
        [shutil.which("az") or "az", *args], capture_output=True, check=True
    ).stdout
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError:
        return out.decode("cp932", errors="replace")


def cmd_logs(env: Env, args: argparse.Namespace) -> None:
    """worker のログ。live は動いている replica から直接読む（すぐ読めるが、0 台に戻ると消える）。
    analytics は Log Analytics から読む（残るが、取り込みに数分かかる）。"""
    app = os.environ["AZURE_WORKER_APP_NAME"]
    group = os.environ["AZURE_RESOURCE_GROUP"]
    if args.source == "live":
        text = _az(
            "containerapp", "logs", "show", "-g", group, "-n", app,
            "--type", "console", "--tail", str(args.tail), "--format", "text",
        )  # fmt: skip
        lines = text.replace("\r", "").split("\n")
    else:
        name = os.environ["AZURE_LOG_ANALYTICS_WORKSPACE_NAME"]
        workspace = _az(
            "monitor", "log-analytics", "workspace", "show", "-g", group, "-n", name,
            "--query", "customerId", "-o", "tsv",
        ).strip()  # fmt: skip
        query = (
            f"ContainerAppConsoleLogs | where ContainerAppName startswith '{app}' "
            f"| where TimeGenerated > ago({args.minutes}m) "
            "| project TimeGenerated, Log | order by TimeGenerated asc"
        )
        found = json.loads(
            _az(
                "monitor",
                "log-analytics",
                "query",
                "-w",
                workspace,
                "--analytics-query",
                query,
                "-o",
                "json",
            )
        )
        lines = [f"{r['TimeGenerated']} {r['Log']}" for r in found]
    keep = [line for line in lines if line and (not args.grep or args.grep in line)]
    print("\n".join(keep))
    say(f"{len(keep)} 行（全 {len(lines)} 行から。条件 {args.grep!r}、source={args.source}）")


def cmd_status(env: Env, args: argparse.Namespace) -> None:
    say(
        f"worker replicas={env.replicas('AZURE_WORKER_APP_NAME')} "
        f"dispatcher replicas={env.replicas('AZURE_DISPATCHER_APP_NAME')}"
    )
    members = env.containers.members.list(PROJECT)
    say(f"members（{PROJECT}）: " + ", ".join(f"{mask_actor(m.id)}={m.roles}" for m in members))
    say(f"github_sim（{REPO}）: {sorted(env.sim_ids())}")
    for s in env.containers.outbox.waiting_suspensions(PROJECT):
        env.show_suspension(s)
    for t in env.containers.timers.list_for_project(PROJECT, "followup"):
        say(f"followup {t.id} status={t.status} note={t.note[:60]!r}")


def cmd_cleanup(env: Env, args: argparse.Namespace) -> None:
    since = datetime.now(UTC) - timedelta(hours=args.hours)
    timers = TimerService(env.containers.timers, ServiceBusInboxScheduler(env.sb))
    active = [
        t
        for t in env.containers.timers.list_for_project(PROJECT, "followup")
        if t.status == "active" and t.created_at >= since
    ]
    for t in active:
        timers.cancel_followup(PROJECT, t.id)
        say(f"フォローアップ {t.id} を取り消した（note={t.note[:60]!r}）")
    say(f"取り消したフォローアップ: {len(active)} 件")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "command", choices=["request", "approve", "console", "logs", "status", "cleanup"]
    )
    parser.add_argument(
        "--text",
        default=(
            f"{REPO} の PR 42 に「M5 の確認です。レビューをお願いします」とコメントしてください。"
        ),
    )
    parser.add_argument("--thread-key", default="")
    parser.add_argument("--decision", choices=["approve", "reject"], default="approve")
    parser.add_argument(
        "--expect",
        choices=["denied-missing-role", "denied-not-member", "executed", "rejected", "ignored"],
        default="executed",
    )
    parser.add_argument("--suspension-id", default="")
    parser.add_argument("--call-id", default="")
    parser.add_argument("--event-id", default="", help="approve: 既存の event_id を使う（再送）")
    parser.add_argument("--resend", action="store_true", help="approve: 別の MessageId で送る")
    parser.add_argument("--settle-seconds", type=int, default=180)
    parser.add_argument("--source", choices=["live", "analytics"], default="live")
    parser.add_argument("--tail", type=int, default=300, help="logs（live、最大300）: 末尾の行数")
    parser.add_argument("--minutes", type=int, default=60, help="logs（analytics）: 何分前から")
    parser.add_argument("--grep", default="", help="logs: この文字列を含む行だけ")
    parser.add_argument("--hours", type=float, default=3)
    args = parser.parse_args()
    configure_logging()
    env = Env()
    try:
        {
            "request": cmd_request,
            "approve": cmd_approve,
            "console": cmd_console,
            "logs": cmd_logs,
            "status": cmd_status,
            "cleanup": cmd_cleanup,
        }[args.command](env, args)
    finally:
        env.sb.close()


if __name__ == "__main__":
    main()

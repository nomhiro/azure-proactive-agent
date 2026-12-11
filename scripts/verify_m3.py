"""M3 の完了条件を、Azure に対して通しで確かめる（docs/design.md 16章）。

自分の Entra ID（az login）で Cosmos DB、Service Bus、Key Vault に入る。待つ時間が長いので、
出力を `tee` でファイルに残す。何度実行してもよい（作ったタイマーは最後に片付ける）。

  brief     短い cron（3分ごと）の仮の schedule を足し、brief が続けて2回起きることを確かめる。
            先に record になるイベントを Ingest に送り、1回目の run だけが報告し、既読になること、
            2回目には渡らないことを見る。終わったら仮の schedule を config から外して片付ける
  followup  エージェントに member_message でフォローアップを頼み（A）、別のものを頼んでから
            取り消し（B）、ストアだけを cancelled にした回が届いても run にならないこと（C）を見る
  scale     worker が 0 replica になるのを待ち、フォローアップを予約して、予定中は 0 のまま、
            期限に起きることを見る（D）
  arm       本番の schedule（平日 9:00 Asia/Tokyo）が正しい UTC 時刻で arm されているかを見る
  cleanup   このスクリプトが作った仮のタイマーと予約を片付ける

使い方: uv run python scripts/verify_m3.py brief | tee <evidence>/brief.txt
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import yaml
from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient
from azure.servicebus import ServiceBusClient, ServiceBusMessage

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
from proactive_agent.registry import config_dir_from_env, load_config
from proactive_agent.schedules import load_schedules
from proactive_agent.store import Containers, RunRecord
from proactive_agent.timer_service import TimerService
from proactive_agent.timers import Timer
from proactive_agent.triage import inbox_event_id

PROJECT = "checkout-demo"
TENANT = "contoso"
TEMP_SCHEDULE_ID = "verify-tmp"
MARKER = "verify-m3"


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
    """Azure への接続をひとまとめにする。"""

    def __init__(self) -> None:
        load_azd_env()
        self.credential = DefaultAzureCredential()
        self.containers = Containers(CosmosSettings.from_env(), self.credential)
        self.settings = Settings.from_env()
        self.sb = ServiceBusClient(self.settings.servicebus_fqdn, self.credential)
        self.timers = TimerService(self.containers.timers, ServiceBusInboxScheduler(self.sb))

    # ---- 見る ----

    def scheduled(self) -> list[tuple[str, datetime]]:
        """inbox に予約されているメッセージ（message_id、予定時刻 UTC）。

        session つきのキューの peek は session のロックを取る。worker が持っている間は取れないので、
        空くまで待つ。
        """
        for attempt in range(24):
            try:
                with self.sb.get_queue_receiver(
                    INBOX_QUEUE, session_id=PROJECT, max_wait_time=5
                ) as r:
                    return [
                        (str(m.message_id), m.scheduled_enqueue_time_utc)
                        for m in r.peek_messages(max_message_count=100)
                        if m.scheduled_enqueue_time_utc
                        and m.scheduled_enqueue_time_utc > datetime.now(UTC)
                    ]
            except Exception as e:
                if attempt == 23:
                    raise
                say(f"peek できない（worker が session を持っている）: {type(e).__name__}。待つ")
                time.sleep(5)
        return []

    def runs_of(self, timer_id: str) -> list[RunRecord]:
        return self.containers.runs.for_event_id_prefix(PROJECT, f"{timer_id}:")

    def timer(self, timer_id: str) -> Timer:
        found = self.containers.timers.get(PROJECT, timer_id)
        if found is None:
            sys.exit(f"timer {timer_id} がない")
        return found

    def worker_replicas(self) -> int:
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
                os.environ["AZURE_WORKER_APP_NAME"],
                "-o",
                "json",
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        return len(json.loads(out))

    # ---- 送る ----

    def send_member_message(self, text: str) -> str:
        """エージェントへの依頼。Teams ボット（M4）の代わりに member_message を直接入れる。"""
        event = InboxEvent(
            event_id=str(uuid.uuid4()),
            tenant_id=TENANT,
            project_id=PROJECT,
            kind="member_message",
            actor_id="verify_m3",
            source="verify_m3",
            received_at=datetime.now(UTC),
            text=text,
            thread_key="verify-m3",  # member_message には thread_key が要る（M4）
        )
        message = ServiceBusMessage(
            event.model_dump_json(exclude_none=True),
            message_id=event.event_id,
            session_id=PROJECT,
            content_type="application/json",
        )
        with self.sb.get_queue_sender(INBOX_QUEUE) as sender:
            sender.send_messages(message)
        return event.event_id

    def send_record_events(self, count: int) -> list[tuple[str, str]]:
        """record になる GitHub の PR イベントを、Ingest の公開 URL に署名して送る。

        (delivery_id, pending の id) を返す。PR の番号と題名は1件ずつ変える（brief が区別できる）。
        """
        config = load_config(config_dir_from_env())
        secret = KeyVaultSecret(
            SecretClient(os.environ["AZURE_KEY_VAULT_ENDPOINT"], self.credential),
            config.sources.sources[GITHUB_SOURCE].secret_name,
        )
        sent = []
        with httpx.Client(timeout=120) as http:
            for i in range(count):
                sample = BY_KEY["pr-opened"]
                payload = sample.build(sample.repo)
                number = 9000 + int(time.time()) % 1000 + i
                payload["pull_request"]["number"] = number
                payload["pull_request"]["title"] = f"{MARKER} 検証用の PR その{i + 1}（#{number}）"
                body = json.dumps(payload, ensure_ascii=False).encode()
                delivery = f"{MARKER}-{uuid.uuid4().hex[:12]}"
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
                sent.append(
                    (delivery, inbox_event_id(event_key_for(GITHUB_SOURCE, delivery), PROJECT))
                )
        return sent

    def sync(self, schedules_dir: Path) -> None:
        for line in self.timers.sync(load_schedules(schedules_dir).specs):
            say(f"sync: {line}")


def real_schedules_dir() -> Path:
    return config_dir_from_env()


def temp_schedules_dir(cron: str) -> Path:
    """本物の schedules.yaml に、短い cron の仮の schedule を足したもの（本物を外すと消される）。"""
    raw = yaml.safe_load((real_schedules_dir() / "schedules.yaml").read_text(encoding="utf-8"))
    project = raw["projects"][PROJECT]
    project["schedules"].append(
        {
            "schedule_id": TEMP_SCHEDULE_ID,
            "cron": cron,
            "include_pending": True,
            "note": (
                "Verification brief. Report the pending events below in two short sentences, "
                "and mention the number of events."
            ),
        }
    )
    directory = Path(tempfile.mkdtemp(prefix="verify-m3-"))
    (directory / "schedules.yaml").write_text(
        yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8"
    )
    return directory


def describe_run(run: RunRecord) -> str:
    finished = f"{run.finished_at:%H:%M:%S}" if run.finished_at else "-"
    return (
        f"run {run.id} {run.status} started={run.started_at:%H:%M:%S} finished={finished} "
        f"round_trips={run.round_trips} tools={run.tool_names} pending={run.pending_event_ids}"
    )


def floor_to_minutes(moment: datetime, minutes: int) -> datetime:
    return moment.replace(minute=moment.minute - moment.minute % minutes, second=0, microsecond=0)


# ---- brief ----


def cmd_brief(env: Env, args: argparse.Namespace) -> None:
    say(f"worker の replica 数（開始時）: {env.worker_replicas()}")
    leftover = env.containers.pending.unread_for_brief(PROJECT, "none", 500)
    say(
        f"すでに未読の保留イベント（M2 の残りなど）: {len(leftover)} 件 "
        f"{[p.id[:8] for p in leftover]}"
    )
    sent = env.send_record_events(args.events)
    ours = {pending_id for _, pending_id in sent}

    def landed() -> bool:
        return all(env.containers.pending.get(PROJECT, i) is not None for i in ours)

    wait_for(landed, "Triage が書く保留イベント", 8)
    say(f"保留イベントが {len(ours)} 件 pending に入った: {sorted(i[:8] for i in ours)}")

    directory = temp_schedules_dir(args.cron)
    say(f"仮の schedule（cron {args.cron}）を足して sync する")
    # 仮の schedule の id は毎回同じ。前の実行の run を数えないよう、
    # sync の後に始まった run だけを見る。
    synced_at = datetime.now(UTC)
    env.sync(directory)
    timer_id = f"sched-{TEMP_SCHEDULE_ID}"
    timer = env.timer(timer_id)
    say(f"次の回: {timer.armed_due_at} UTC。予約されているメッセージ: {env.scheduled()}")
    say(f"worker の replica 数（予定中）: {env.worker_replicas()}")

    def two_completed() -> list[RunRecord] | None:
        done = [
            r
            for r in env.runs_of(timer_id)
            if r.status == "completed" and r.started_at >= synced_at
        ]
        return done if len(done) >= 2 else None

    runs = wait_for(two_completed, "続けて2回の brief", args.timeout_minutes)
    first, second = runs[0], runs[1]
    say("---- 1回目の brief ----")
    say(describe_run(first))
    say(f"最終応答:\n{first.final_text}")
    say("---- 2回目の brief ----")
    say(describe_run(second))
    say(f"最終応答:\n{second.final_text}")

    brief_id = first.event_ids[0]
    marked = {
        i: env.containers.pending.get(PROJECT, i).read_by  # type: ignore[union-attr]
        for i in ours
    }
    checks = {
        "1回目に送った保留イベントがすべて渡った": ours <= set(first.pending_event_ids),
        "送った保留イベントは1回目の brief が既読にした": set(marked.values()) == {brief_id},
        "2回目には渡っていない": not (ours & set(second.pending_event_ids)),
        "1回目の最終応答がある": bool(first.final_text),
        "2回の run の event_id が違う（回ごとに arm し直した）": first.event_ids
        != second.event_ids,
    }
    after = env.timer(timer_id)
    say(
        f"timer: fired_due={after.fired_due_at} fired_at={after.fired_at} "
        f"completed={after.completed_token} armed_due={after.armed_due_at}"
    )
    for run in (first, second):
        due = floor_to_minutes(run.started_at, 3) if args.cron.startswith("*/3") else None
        if due:
            say(
                f"run {run.id[:8]} の開始は予定の {(run.started_at - due).total_seconds():.1f} 秒後"
            )
    for name, ok in checks.items():
        say(f"{'OK' if ok else 'NG'} {name}")

    if not args.keep:
        cmd_cleanup(env, args)
    if not all(checks.values()):
        sys.exit(1)


# ---- followup ----


def find_followup(env: Env, marker: str, since: datetime) -> Timer | None:
    found = [
        t
        for t in env.containers.timers.list_for_project(PROJECT, "followup")
        if marker in t.note and t.created_at >= since
    ]
    return found[0] if found else None


def cmd_followup(env: Env, args: argparse.Namespace) -> None:
    started = datetime.now(UTC)
    run_id = uuid.uuid4().hex[:6]
    marker = {k: f"{MARKER}-{k}-{run_id}" for k in "ABC"}

    due_a = started + timedelta(minutes=args.a_minutes)
    due_b = started + timedelta(minutes=args.b_minutes)
    ask_a = (
        f"Please set one follow-up for {due_a.isoformat(timespec='seconds')} (UTC). "
        f"The note must contain the exact text {marker['A']}. Reply with the timer id."
    )
    ask_b = (
        f"Please set one follow-up for {due_b.isoformat(timespec='seconds')} (UTC). "
        f"The note must contain the exact text {marker['B']}. Reply with the timer id."
    )
    say(f"A を頼む（期限 {due_a:%H:%M:%S}Z）と B を頼む（期限 {due_b:%H:%M:%S}Z）")
    env.send_member_message(ask_a)
    env.send_member_message(ask_b)
    fu_a = wait_for(lambda: find_followup(env, marker["A"], started), "A のフォローアップ", 8)
    fu_b = wait_for(lambda: find_followup(env, marker["B"], started), "B のフォローアップ", 8)
    say(f"A: {fu_a.id} due={fu_a.armed_due_at}（{(fu_a.armed_due_at - fu_a.created_at)}後）")
    say(f"B: {fu_b.id} due={fu_b.armed_due_at}")

    say(f"B を取り消すよう頼む（{fu_b.id}）")
    env.send_member_message(f"Cancel the follow-up with timer id {fu_b.id}. Reply when done.")
    wait_for(lambda: env.timer(fu_b.id).status == "cancelled", "B の取り消し", 8)
    gone = fu_b.armed_token not in "".join(i for i, _ in env.scheduled())
    say(f"B: status=cancelled。予約されたメッセージは取り消された: {gone}")

    # C: ストアだけを cancelled にする。取り消しに失敗した状況（予約は残る）を作る。
    due_c = datetime.now(UTC) + timedelta(minutes=args.c_minutes)
    fu_c = env.timers.set_followup(TENANT, PROJECT, due_c, f"{marker['C']} 取り消し済みの回")
    stored = env.timer(fu_c.id)
    env.containers.timers.replace(
        stored.model_copy(update={"status": "cancelled"})  # armed_* は残す（ストアだけの取り消し）
    )
    say(f"C: {fu_c.id} due={due_c:%H:%M:%S}Z をストアだけ cancelled にした。予約は残っている")

    def fired(timer_id: str) -> Timer | None:
        t = env.timer(timer_id)
        return t if t.status == "done" else None

    done_a = wait_for(lambda: fired(fu_a.id), "A が起きて done になる", args.timeout_minutes)
    runs_a = env.runs_of(fu_a.id)
    say(
        f"A: 期限 {fu_a.armed_due_at:%H:%M:%S}Z、worker が受けたのは {done_a.fired_at:%H:%M:%S.%f}Z"
        f"（{(done_a.fired_at - fu_a.armed_due_at).total_seconds():.1f} 秒後）"
    )
    for run in runs_a:
        say(
            f"A: {describe_run(run)} 開始は期限の "
            f"{(run.started_at - fu_a.armed_due_at).total_seconds():.1f} 秒後"
        )
        say(f"A の最終応答:\n{run.final_text}")

    wait_until = max(due_b, due_c) + timedelta(seconds=90)
    while datetime.now(UTC) < wait_until:
        time.sleep(10)
    runs_b, runs_c = env.runs_of(fu_b.id), env.runs_of(fu_c.id)
    still = [m for m, _ in env.scheduled() if fu_b.id in m or fu_c.id in m]
    final_c = env.timer(fu_c.id)
    checks = {
        "A は期限に起きて run になり、done になった": bool(runs_a) and done_a.status == "done",
        "B（ツールで取り消し）は run にならない": runs_b == [],
        "B の予約メッセージは取り消された": gone,
        "C（ストアだけ取り消し）は run にならない": runs_c == [],
        "C の予約メッセージは届いて消費された（予約に残っていない）": not still,
        "C は cancelled のまま（done にならない）": final_c.status == "cancelled",
    }
    for name, ok in checks.items():
        say(f"{'OK' if ok else 'NG'} {name}")
    say("C の Discard は worker のログの「判定=timer は cancelled」で確かめる")
    if not args.keep:
        for timer in (fu_a, fu_b, fu_c):
            try:
                env.timers.cancel_followup(PROJECT, timer.id)
            except Exception as e:
                say(f"片付け {timer.id}: {e}")
    if not all(checks.values()):
        sys.exit(1)


# ---- scale ----


def cmd_scale(env: Env, args: argparse.Namespace) -> None:
    say("worker が 0 replica になるのを待つ")
    wait_for(lambda: env.worker_replicas() == 0, "worker が 0 になる", 15, every=20)
    due = datetime.now(UTC) + timedelta(minutes=args.minutes)
    timer = env.timers.set_followup(TENANT, PROJECT, due, f"{MARKER}-D 起きて、ひとこと答えて")
    say(f"D: {timer.id} 期限 {due:%H:%M:%S}Z を予約した。予約: {env.scheduled()}")
    seen: list[tuple[str, int]] = []
    while datetime.now(UTC) < due + timedelta(minutes=args.timeout_minutes):
        replicas = env.worker_replicas()
        seen.append((f"{datetime.now(UTC):%H:%M:%S}", replicas))
        say(f"worker replicas={replicas} timer={env.timer(timer.id).status}")
        if env.timer(timer.id).status == "done":
            break
        time.sleep(20)
    done = env.timer(timer.id)
    before_due = [n for t, n in seen if t < f"{due:%H:%M:%S}"]
    say(f"期限までの replica 数の観測: {before_due}")
    if done.fired_at:
        say(
            f"D: 期限の {(done.fired_at - due).total_seconds():.1f} 秒後に worker が受けた"
            "（0 からの起動を含む）"
        )
    for run in env.runs_of(timer.id):
        say(
            f"D: {describe_run(run)} 開始は期限の {(run.started_at - due).total_seconds():.1f} 秒後"
        )
    ok = bool(before_due) and set(before_due) == {0} and done.status == "done"
    say(f"{'OK' if ok else 'NG'} 予定の間は 0 replica のまま、期限に起きた")
    if not ok:
        sys.exit(1)


# ---- arm と cleanup ----


def cmd_arm(env: Env, args: argparse.Namespace) -> None:
    timer = env.timer("sched-morning-brief")
    spec = next(s for s in load_schedules(real_schedules_dir()).specs if s.timer_id == timer.id)
    from proactive_agent.timers import next_occurrence

    expected = next_occurrence(spec.cron, spec.timezone, datetime.now(UTC))
    peeked = {m: due for m, due in env.scheduled() if m.startswith(f"{timer.id}:")}
    say(f"cron {spec.cron} {spec.timezone}。ストアの armed_due_at={timer.armed_due_at}")
    say(f"期待する次の回（UTC）: {expected}。peek した予約: {peeked}")
    ok = (
        timer.armed_due_at == expected
        and timer.armed_token is not None
        and any(
            m == f"{timer.id}:{timer.armed_token}" and due == expected for m, due in peeked.items()
        )
    )
    say(
        f"{'OK' if ok else 'NG'} 本番の brief は {expected:%a %Y-%m-%d %H:%M} UTC に arm されている"
    )
    if not ok:
        sys.exit(1)


def cmd_cleanup(env: Env, args: argparse.Namespace) -> None:
    say("仮の schedule を config から外して sync する（cancelled にして予約を取り消す）")
    env.sync(real_schedules_dir())
    left = [m for m, _ in env.scheduled() if TEMP_SCHEDULE_ID in m]
    say(f"仮の schedule の予約メッセージの残り: {left}")
    for timer in env.containers.timers.list_for_project(PROJECT, "followup"):
        if MARKER in timer.note and timer.status == "active":
            env.timers.cancel_followup(PROJECT, timer.id)
            say(f"片付け: フォローアップ {timer.id} を取り消した")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["brief", "followup", "scale", "arm", "cleanup"])
    parser.add_argument("--events", type=int, default=3, help="brief の前に送る record イベント数")
    parser.add_argument("--cron", default="*/3 * * * *")
    parser.add_argument("--timeout-minutes", type=float, default=20)
    parser.add_argument("--a-minutes", type=float, default=5)
    parser.add_argument("--b-minutes", type=float, default=8)
    parser.add_argument("--c-minutes", type=float, default=4)
    parser.add_argument("--minutes", type=float, default=6, help="scale: 予約する期限までの分")
    parser.add_argument("--keep", action="store_true", help="片付けない")
    args = parser.parse_args()
    configure_logging()
    env = Env()
    try:
        {
            "brief": cmd_brief,
            "followup": cmd_followup,
            "scale": cmd_scale,
            "arm": cmd_arm,
            "cleanup": cmd_cleanup,
        }[args.command](env, args)
    finally:
        env.sb.close()


if __name__ == "__main__":
    main()

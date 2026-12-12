"""M6（ルールの更新）の完了条件を、Azure に対して確かめる（docs/design.md 19章）。

確認用プロジェクト verify-m6（担当 repo は config/assignments.yaml の contoso/verify-m6-app）で、
エージェントを起こさないルール（record と ignore）だけを使う。イベントは、運用コンソールと同じ経路
（Key Vault の秘密で署名して Ingest に POST）で送る。ルールの操作は scripts/rules.py を使い、
ここでは送信、判断の待ち受け、結果の突き合わせ、Triage のログの待ち受けだけをする。
状態は --state の JSON に残す（送ったイベントの label と event_key）。

  send        label をつけてイベントを送る（--sample、--count、--action で type を変える）
  wait        label のイベントの判断が出るまで待ち、判断と版、控えの有無を出す
  check-shadow  案の影の評価が、期待したイベントだけを変えると言っているかを確かめる
  wait-read   Triage が版 V を読んだログを待ち、切り替えから読み直しまでの秒数を出す
  status      有効な版、メンバー、タイマー、replica の数、キューの長さを出す
  cleanup     後片付けの状態を確かめる（有効な版、メンバー、replica、タイマー）
  console     本物のコンソール（build_console と FastAPI のルート）の「ルール」の画面を、
              TestClient で GET / POST する（--step page、evaluate、activate、rollback）。
              押す人は az login の本人

使い方: uv run python scripts/verify_m6.py send --state s.json --label v1 --sample pr-opened
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient
from azure.servicebus import ServiceBusClient
from fastapi.testclient import TestClient

from proactive_agent.approvals import mask_actor
from proactive_agent.config import CosmosSettings, Settings, load_azd_env
from proactive_agent.console.__main__ import CosmosTimeline, HttpxPoster, build_console
from proactive_agent.console.app import Console, create_app
from proactive_agent.gateway import GITHUB_SOURCE, event_key_for
from proactive_agent.ingest_app import KeyVaultSecret
from proactive_agent.registry import config_dir_from_env, load_config
from proactive_agent.store import Containers

PROJECT = "verify-m6"
REPO = "contoso/verify-m6-app"
APPS = (
    "AZURE_WORKER_APP_NAME",
    "AZURE_INGEST_APP_NAME",
    "AZURE_TRIAGE_APP_NAME",
    "AZURE_DISPATCHER_APP_NAME",
    "AZURE_CHAT_APP_NAME",
)


def say(message: str = "") -> None:
    print(f"{datetime.now(UTC):%H:%M:%S}Z {message}", flush=True)


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"labels": {}}


def save(path: Path, state: dict) -> None:
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


class Env:
    def __init__(self) -> None:
        load_azd_env()
        self.credential = DefaultAzureCredential()
        self.containers = Containers(CosmosSettings.from_env(), self.credential)
        self.az = shutil.which("az") or "az"
        self.group = os.environ["AZURE_RESOURCE_GROUP"]

    def console(self) -> Console:
        secret_name = load_config(config_dir_from_env()).sources.sources[GITHUB_SOURCE].secret_name
        return Console(
            os.environ["AZURE_INGEST_URL"],
            KeyVaultSecret(
                SecretClient(os.environ["AZURE_KEY_VAULT_ENDPOINT"], self.credential), secret_name
            ),
            HttpxPoster(),
            CosmosTimeline(self.containers),
        )

    def az_json(self, *args: str):
        out = subprocess.run([self.az, *args, "-o", "json"], capture_output=True, text=True)
        if out.returncode != 0:
            sys.exit(f"az {' '.join(args[:3])} が失敗: {out.stderr[:300]}")
        return json.loads(out.stdout or "null")

    def replicas(self, app_key: str) -> int:
        found = self.az_json(
            "containerapp", "replica", "list", "-g", self.group, "-n", os.environ[app_key]
        )
        return len(found)

    def triage_log(self, tail: int = 300) -> list[dict]:
        """Triage のコンソールログ。Log Analytics は数分遅れるので、アプリのログを直接読む。"""
        out = subprocess.run(
            [self.az, "containerapp", "logs", "show", "-g", self.group]
            + ["-n", os.environ["AZURE_TRIAGE_APP_NAME"], "--type", "console"]
            + ["--tail", str(tail), "--format", "json"],
            capture_output=True,
            text=True,
        )
        rows = []
        for line in out.stdout.splitlines():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return rows


def cmd_send(env: Env, args) -> None:
    state = load(args.state)
    console = env.console()
    sent = state["labels"].setdefault(args.label, [])
    for _ in range(args.count):
        t0 = time.monotonic()
        result = console.send(args.sample, repo=args.repo, action=args.action)
        entry = {
            "delivery_id": result.delivery_id,
            "event_key": event_key_for(GITHUB_SOURCE, result.delivery_id),
            "sample": args.sample,
            "status": result.status,
            "sent_at": datetime.now(UTC).isoformat(),
        }
        sent.append(entry)
        say(
            f"送信 label={args.label} {args.sample} action={args.action or '-'} "
            f"HTTP {result.status} {time.monotonic() - t0:.1f}s event_key={entry['event_key']}"
        )
        if result.status != 202:
            save(args.state, state)
            sys.exit(f"202 でない: {result.response}")
    save(args.state, state)


def decisions_of(env: Env, event_key: str):
    return [d for d in env.containers.decisions.for_event(event_key) if d.decided_by != "dedupe"]


def cmd_wait(env: Env, args) -> None:
    state = load(args.state)
    entries = state["labels"][args.label]
    deadline = time.monotonic() + args.timeout_minutes * 60
    found: dict[str, list] = {}
    while True:
        found = {e["event_key"]: decisions_of(env, e["event_key"]) for e in entries}
        if all(found.values()):
            break
        if time.monotonic() > deadline:
            sys.exit(
                f"{args.timeout_minutes} 分で判断が揃わなかった: "
                f"{[k for k, v in found.items() if not v]}"
            )
        time.sleep(8)
    ok = True
    for key, docs in found.items():
        for d in docs:
            archived = env.containers.archive.get(key) is not None
            say(
                f"判断 {key} {d.event_type} → {d.decision} by={d.decided_by} rule={d.rule_id} "
                f"org={d.org_version} project={d.project_version} ruleset={d.ruleset_version} "
                f"status={d.status} 本文の控え={'あり' if archived else 'なし'} "
                f"decided_at={d.decided_at:%H:%M:%S}Z"
            )
            ok &= archived
            if args.expect_decision and d.decision != args.expect_decision:
                say(f"NG: decision が {args.expect_decision} でない")
                ok = False
            if args.expect_version and d.project_version != args.expect_version:
                say(f"NG: project_version が {args.expect_version} でない")
                ok = False
    say(f"{'OK' if ok else 'NG'} label={args.label} {len(entries)} 件")
    if not ok:
        sys.exit(1)


def cmd_check_shadow(env: Env, args) -> None:
    state = load(args.state)
    proposal = env.containers.rules.get_proposal(PROJECT, args.proposal)
    if proposal is None or proposal.shadow is None:
        sys.exit("案か影の評価がない")
    report = proposal.shadow
    expected = {e["event_key"] for label in args.expect_label for e in state["labels"][label]}
    unchanged = {e["event_key"] for label in args.unchanged_label for e in state["labels"][label]}
    changed = {r.event_key for r in report.changed}
    say(
        f"影の評価 base={report.base_version} candidate={report.candidate_version} "
        f"再生 {report.replayed} 件、再生できない {report.unreplayable} 件、"
        f"変わる {len(changed)} 件"
    )
    for r in report.changed:
        say(
            f"  {r.event_key} {r.event_type} 記録={r.recorded.decision}({r.recorded.rule_id}) "
            f"base={r.base.decision}({r.base.rule_id}) 候補={r.candidate.decision}"
            f"({r.candidate.rule_id}) quieting={r.quieting} caution={r.caution}"
        )
    checks = {
        "変わるイベントの集合が、期待した label のイベントと一致": changed == expected,
        "変わらないはずのイベントは一覧にない": not (changed & unchanged),
        "変わらないはずのイベントも再生されている（空の評価ではない）": report.replayed
        >= len(expected) + len(unchanged),
    }
    if args.expect_base and args.expect_candidate:
        checks["base と候補の判断が期待どおり"] = all(
            (r.base.decision, r.candidate.decision) == (args.expect_base, args.expect_candidate)
            for r in report.changed
        )
    for name, ok in checks.items():
        say(f"{'OK' if ok else 'NG'} {name}")
    if not all(checks.values()):
        sys.exit(1)


def cmd_wait_read(env: Env, args) -> None:
    active = env.containers.rules.get_active(PROJECT)
    assert active is not None
    switched_at = active.history[-1].at
    server_ts = datetime.fromtimestamp(active.written_ts, UTC) if active.written_ts else None
    stamp_ts = f"{server_ts:%H:%M:%S}Z" if server_ts else "なし"
    say(
        f"有効な版の印 version={active.version} 履歴の最後 {active.history[-1].kind} "
        f"at={switched_at:%H:%M:%S.%f}Z サーバーの _ts={stamp_ts}"
    )
    needle = f"version={args.version}"
    deadline = time.monotonic() + args.timeout_minutes * 60
    while True:
        for row in env.triage_log():
            text = str(row.get("Log") or row.get("log") or row)
            if (
                "プロジェクトのルールを読んだ" in text
                and f"project={PROJECT}" in text
                and needle in text
            ):
                stamp = str(row.get("TimeStamp") or row.get("timestamp") or "")
                say(f"Triage のログ: {text.strip()[:200]}")
                say(f"ログの時刻 {stamp}")
                try:
                    read_at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                except ValueError:
                    return
                if read_at >= switched_at.replace(microsecond=0):
                    say(
                        f"切り替え（履歴の at）から読み直しまで "
                        f"{(read_at - switched_at).total_seconds():.1f} 秒"
                    )
                    if server_ts:
                        say(f"サーバーの _ts から {(read_at - server_ts).total_seconds():.1f} 秒")
                    return
        if time.monotonic() > deadline:
            sys.exit(
                f"{args.timeout_minutes} 分で Triage が版 {args.version} を読んだログが出なかった"
            )
        time.sleep(5)


def cmd_status(env: Env, args) -> None:
    c = env.containers
    active = c.rules.get_active(PROJECT)
    say(f"{PROJECT} 有効な版 {active.version if active else None}")
    if active:
        for h in active.history:
            by = "seed" if h.by == "seed" else mask_actor(h.by)
            say(f"  {h.at:%H:%M:%S}Z {h.kind} {h.from_version} → {h.to_version} by={by}")
    say(f"members {[(mask_actor(m.id), m.roles) for m in c.members.list(PROJECT)]}")
    timers = c.timers.all()
    say(
        f"timers 全体 {len(timers)} 件、{PROJECT} のもの "
        f"{[t.id for t in timers if t.project_id == PROJECT]}"
    )
    for t in timers:
        if t.status == "active":
            say(f"  active: {t.project_id} {t.id} {t.armed_due_at}")
    for key in APPS:
        say(f"{key} replicas={env.replicas(key)}")
    ns = os.environ["AZURE_SERVICEBUS_NAMESPACE"]
    for q in ("events", "inbox", "outbox"):
        counts = env.az_json(
            "servicebus", "queue", "show", "-g", env.group, "--namespace-name", ns, "-n", q,
            "--query", "countDetails",
        )  # fmt: skip
        say(
            f"queue {q} active={counts['activeMessageCount']} "
            f"scheduled={counts['scheduledMessageCount']}"
        )


def cmd_cleanup(env: Env, args) -> None:
    c = env.containers
    active = c.rules.get_active(PROJECT)
    timers = c.timers.all()
    brief = [t for t in timers if t.id == "sched-morning-brief" and t.status == "active"]
    checks = {
        f"{PROJECT} の有効な版が {args.expect_version}": bool(
            active and active.version == args.expect_version
        ),
        "メンバーの行がない": not c.members.list(PROJECT),
        "verify-m6 のタイマーがない": not [t for t in timers if t.project_id == PROJECT],
        "checkout-demo の朝の brief が active": bool(brief)
        and str(brief[0].armed_due_at).startswith("2026-12-14 00:00:00"),
        "active なタイマーは brief の1件だけ": len([t for t in timers if t.status == "active"])
        == 1,
    }
    for key in APPS:
        checks[f"{key} の replica が 0"] = env.replicas(key) == 0
    for name, ok in checks.items():
        say(f"{'OK' if ok else 'NG'} {name}")
    if not all(checks.values()):
        sys.exit(1)


def text_of(page: str) -> str:
    """HTML のタグを外して、空白をつめた文章にする。"""
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", page))).strip()


def cmd_console(env: Env, args) -> None:
    """本物のコンソールの「ルール」の画面を、押す前と後の保存の状態といっしょに確かめる。"""
    before = env.containers.rules.get_active(PROJECT)
    say(
        f"押す前: 有効な版 {before.version if before else None}、"
        f"履歴 {len(before.history) if before else 0} 件"
    )
    with ServiceBusClient(Settings.from_env().servicebus_fqdn, env.credential) as servicebus:
        client = TestClient(
            create_app(build_console(env.credential, servicebus)), base_url="http://127.0.0.1:8765"
        )
        base = f"/rules/{PROJECT}"
        headers = {"Host": "127.0.0.1:8765"}
        if args.step == "page":
            response = client.get(base)
        else:
            form = {
                "evaluate": {"proposal_id": args.proposal, "days": str(args.days)},
                "activate": {
                    "proposal_id": args.proposal,
                    "reason": args.reason,
                    **({"accept_quieting": "1"} if args.accept_quieting else {}),
                },
                "rollback": {"to_version": args.version or "", "reason": args.reason},
            }[args.step]
            response = client.post(
                f"{base}/{args.step}", data=form, headers=headers, follow_redirects=False
            )
        verb = "GET" if args.step == "page" else "POST"
        say(f"{verb} {base}/{args.step} -> HTTP {response.status_code}")
        if response.status_code == 303:
            location = response.headers["location"]
            say(f"  リダイレクト先 {location}")
            response = client.get(location)
            say(f"  GET {location} -> HTTP {response.status_code}")
        page = response.text
        if args.save_html:
            args.save_html.write_text(page, encoding="utf-8")
        for kind in ("done", "error"):
            found = re.search(rf'<div class="banner {kind}">(.*?)</div>', page, re.S)
            if found:
                say(f"  画面の{kind}: {text_of(found.group(1))}")
        plain = text_of(page)
        for pattern in (r"有効な版 版 \S+ （ルール \d+ 件）", r"履歴.*?案と影の評価"):
            found = re.search(pattern, plain)
            if found:
                say(f"  画面: {found.group(0)[:900]}")
        for found in re.finditer(
            r"(prop-[0-9a-f]+) (\w+) (\w+) base .*?(?=prop-[0-9a-f]+ \w+ \w+ base|$)", plain
        ):
            say(f"  案: {found.group(0)[:700]}")
    after = env.containers.rules.get_active(PROJECT)
    say(
        f"押した後: 有効な版 {after.version if after else None}、"
        f"履歴 {len(after.history) if after else 0} 件"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "command",
        choices=["send", "wait", "check-shadow", "wait-read", "status", "cleanup", "console"],
    )
    parser.add_argument("--state", type=Path, default=Path("verify_m6_state.json"))
    parser.add_argument("--label", help="send と wait の label")
    parser.add_argument("--sample", default="pr-opened")
    parser.add_argument("--action", help="payload の action を上書きして type を変える")
    parser.add_argument("--repo", default=REPO)
    parser.add_argument("--count", type=int, default=1)
    parser.add_argument("--expect-decision")
    parser.add_argument("--expect-version", help="wait: project_version、cleanup: 有効な版")
    parser.add_argument(
        "--version", help="wait-read: Triage が読むはずの版。console の rollback: 戻す版"
    )
    parser.add_argument("--proposal")
    parser.add_argument("--expect-label", action="append", default=[])
    parser.add_argument("--unchanged-label", action="append", default=[])
    parser.add_argument("--expect-base")
    parser.add_argument("--expect-candidate")
    parser.add_argument(
        "--step", choices=["page", "evaluate", "activate", "rollback"], default="page"
    )
    parser.add_argument("--reason", default="")
    parser.add_argument("--days", type=int, default=14)
    parser.add_argument("--accept-quieting", action="store_true")
    parser.add_argument("--save-html", type=Path, help="console: 返ってきた HTML を保存する")
    parser.add_argument("--timeout-minutes", type=float, default=6)
    args = parser.parse_args()
    {
        "send": cmd_send,
        "wait": cmd_wait,
        "check-shadow": cmd_check_shadow,
        "wait-read": cmd_wait_read,
        "status": cmd_status,
        "cleanup": cmd_cleanup,
        "console": cmd_console,
    }[args.command](Env(), args)


if __name__ == "__main__":
    main()

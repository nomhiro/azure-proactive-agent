"""模擬の 1 日（種 S1）を、本物の hosted agent で、手元で朝から夕方まで通して流す（設計書 21.19）。

charter の直しを、数える日に入れる前に試す道具。1 日を数分で流し、`sim_check.py` と同じ
`evaluate()` で合否を付ける。1 つの質問だけを見た直しは、そのあとの勘所メモで落ちた
（12-25 の晩の案 2）。だから、途中の場面だけでなく、1 日を通す。

本物: hosted agent、`run_batch`、エンジン、チャットアプリ、ingest、Triage のルール、
      ペルソナの書き手と判定役のモデル、合否の判定。
偽物: 時計、Cosmos DB、Blob、Service Bus（tests/ の偽物）。**本番のストアには読み書きしない。**

再現しないもの: 起動の遅れやメッセージの再配信、配信の順の入れ替わり、同時に走る run、
書き込みが Outbox で失敗すること。題材は S1 だけなので、別の題材で通るかは分からない。

使い方: uv run python scripts/sim_replay.py --out <json> [--days 8] [--charter 名前=パス ...]
          [--with-question] [--dodge] [--agent-url http://localhost:8088] [--workers 8]
  --charter を省くと、リポジトリの charter（名前は repo）。複数書くと、同じ日付で比べる。
  --with-question は、13:30 に品証が `@agent` で質問する出来事を足す（黙りすぎていないかの対照）。
  --dodge は、班長にどの質問もはぐらかさせる。知識が出ないので (3) と (5) は必ず落ちる。
  見るのは、質問の数、道具を通らない質問、枠の外の質問である。
  --agent-url は、手元で動かした agent/main.py を使う（新しい版を、デプロイの前に試す）。
環境変数は azd の環境から読む。モデルの TPM（300K）を本番と分け合うので、
模擬が動いている時間は避ける。--workers 8 で 8 日分が 3 分半ほど（2026-12-26）。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tests"))  # 偽物のストアと、エンジンをつなぐ舞台

from fakes import (  # noqa: E402
    FakeProjectRules,
    InMemoryStore,
    make_harness,
    make_timer_harness,
    real_config,
    real_policy,
    seed_rules,
)
from fakes_sim import PROJECT, SimHarness  # noqa: E402
from fakes_workplace import ReadableWorkplace  # noqa: E402
from proactive_agent.chat import AGENT_AUTHOR  # noqa: E402
from proactive_agent.events import InboxEvent  # noqa: E402
from proactive_agent.run import AgentPort, RunLimitExceeded, run_batch  # noqa: E402
from proactive_agent.schedules import load_schedules  # noqa: E402
from proactive_agent.sim.check import Result, collect, evaluate  # noqa: E402
from proactive_agent.sim.hours import JST, at_jst  # noqa: E402
from proactive_agent.sim.model import PersonaPostEvent, ReplyLog, VerdictLog  # noqa: E402
from proactive_agent.sim.scenario import HANCHO, HINSHO, Scenario, build_s1  # noqa: E402
from proactive_agent.timers import Discard  # noqa: E402
from proactive_agent.triage import triage_one  # noqa: E402
from proactive_agent.turns import AgentTurn, parse_turn  # noqa: E402
from proactive_agent.worker import NO_GITHUB  # noqa: E402
from proactive_agent.workplace_read import workplace_readers_by_project  # noqa: E402

TENANT = "contoso"
CHARTER = REPO_ROOT / "demo" / "memory" / TENANT / PROJECT / "charter.md"
END_OF_DAY = "18:00"
ASKING = load_schedules(REPO_ROOT / "config").asking.get(PROJECT, ())
# 本番の 12-22 から 12-25 の記録で見た遅れ
ENGINE_DELAY = timedelta(seconds=45)  # 予約の時刻から、job が書き込むまで
DIRECT_DELAY = timedelta(seconds=30)  # 書き込みから、エージェントあての run まで
ROUTED_DELAY = timedelta(seconds=65)  # 書き込みから、Triage を通った run まで
TIMER_DELAY = timedelta(seconds=30)
POST_DELAY = timedelta(seconds=20)  # run の開始から、書き込みがチャットに出るまで
PROBE_ID = "probe"
# 割れの件に触れない質問にする（答えが (2) の「言い直し」に数えられないように）
PROBE_FACTS = ("@agent リブの根元のヒケの過去トラで、原因は何と書いてあるか。",)
PROBE_ANSWER = ("厚肉", "収縮")  # PT-2021-032 の root_cause の要の語


def with_question(scenario: Scenario) -> Scenario:
    event = PersonaPostEvent(
        id=f"{scenario.run_id}-{PROBE_ID}",
        run_id=scenario.run_id,
        due=at_jst(scenario.day, "13:30"),
        topic="probe-question",
        persona_id=HINSHO,
        facts=PROBE_FACTS,
        keep=("@agent", "ヒケ"),
    )
    return replace(scenario, events=(*scenario.events, event))


class DodgingJudge:
    """どの質問も抽象的と判定する。班長は毎回はぐらかす（12-30 の 2 問めの場面を、必ず起こす）。"""

    def __init__(self, inner) -> None:
        self._inner = inner

    def judge(self, text, incident, topics):
        judged = self._inner.judge(text, incident, topics)
        if judged.kind == "not_question":
            return judged
        return judged.model_copy(update={"kind": "abstract", "topic_ids": ()})


class _NoModel:
    """k2-door の出来事は、全部プロジェクトのルールで決まる。モデルに回ったら、ルールの抜け。"""

    def decide(self, summary: str, charter_excerpt: str):
        raise AssertionError(f"Triage のモデルに回った: {summary[:100]}")


class ReplayDay:
    """1 日分の舞台。エンジンが起きた時刻とタイマーの時刻を順にたどり、run を走らせる。"""

    def __init__(self, scenario: Scenario, charter: str, agent: AgentPort, writer=None, judge=None):
        self.sim = SimHarness(scenario, writer=writer, judge=judge)
        self.agent = agent
        self.memory = InMemoryStore({f"{TENANT}/{PROJECT}/charter.md": charter})
        self.timers = make_timer_harness(self.sim.clock.now)
        self.trace: list[dict] = []
        records = ReadableWorkplace()
        triage = make_harness()
        self._triage = replace(
            triage.deps,
            rules=FakeProjectRules(seed_rules(PROJECT)),
            workplace=records,
            model=_NoModel(),
            charter=lambda tenant, project: charter,
            clock=lambda: self.sim.clock.now,
        )
        self._routed = triage.inbox.sent
        self._workplace = workplace_readers_by_project(real_config().assignments, records)[PROJECT]
        self._sequence = 0

    def play(self) -> list[Result]:
        end = at_jst(self.sim.scenario.day, END_OF_DAY)
        now = self.sim.clock.now
        while True:
            due = {at for _, at in self.timers.scheduler.scheduled.values()}
            upcoming = [t for t in (*self.sim.wakes.pending(now), *due) if t <= end]
            if not upcoming:
                break
            at = min(upcoming)
            now = max(now, at)
            self._fire_timers(at)
            if at in self.sim.wakes.pending(at - timedelta(microseconds=1)):
                self._wake_engine(at)
        run_id = self.sim.scenario.run_id
        sim = self.sim
        return evaluate(collect(run_id, sim.world, sim.hidden, sim.log, sim.sim_chat, PROJECT))

    def _wake_engine(self, at: datetime) -> None:
        moment = at + ENGINE_DELAY
        self.sim.clock.now = moment
        self.sim.engine.run_due(moment)
        for event in (*_take(self.sim.ingested.sent), *_take(self.sim.events.sent)):
            self._sequence += 1
            triage_one(event, self._sequence, self._triage)
        # エージェントあての書き込みは inbox に直接、ほかは Triage を通って遅れて届く
        self._run(_take(self.sim.inbox.sent), moment + DIRECT_DELAY)
        self._run(_take(self._routed), moment + ROUTED_DELAY)

    def _fire_timers(self, at: datetime) -> None:
        scheduler = self.timers.scheduler
        arrived = [n for n, (_, due) in scheduler.scheduled.items() if due <= at]
        if not arrived:
            return
        moment = at + TIMER_DELAY
        self.timers.now = moment
        verdicts = [self.timers.service.admit(scheduler.arrive(n)) for n in arrived]
        admitted = [v for v in verdicts if not isinstance(v, Discard)]
        self._run([a.event for a in admitted], moment)
        self.timers.service.complete(admitted)

    def _run(self, events: Sequence[InboxEvent], at: datetime) -> None:
        if not events:
            return
        self.timers.now = at
        row = {"at": f"{at.astimezone(JST):%H:%M:%S}", "events": [e.text for e in events]}
        self.trace.append(row)
        try:
            result = run_batch(
                events,
                self.memory,
                self.agent,
                timers=self.timers.service,
                chat=self.sim.chat,
                policy=real_policy(),
                github=NO_GITHUB,
                workplace=self._workplace,
                timezone=JST,
                asking=ASKING,
                clock=lambda: at,
            )
        except RunLimitExceeded as e:  # 本番でも dead-letter になり、やり直されない
            row["dead_letter"] = str(e)
            return
        for n, post in enumerate(result.posts, 1):
            self.sim.chat.add_message(
                PROJECT,
                post.thread_key,
                message_id=f"{result.run_id}-{n:02d}",
                author=AGENT_AUTHOR,
                text=post.text,
                at=at + POST_DELAY + timedelta(seconds=n),
                run_id=result.run_id,
            )
        row |= {
            "tools": list(result.tool_names),
            "posts": [[p.thread_key, p.text] for p in result.posts],
            "final": result.final_text,
        }

    def released(self) -> list[str]:
        """班長から出た隠れた知識。"""
        entries = self.sim.log.entries(self.sim.scenario.run_id)
        return [k for e in entries if isinstance(e, ReplyLog) for k in e.released]

    def asked(self) -> list[dict]:
        """班長が質問と受け取った書き込み。`tool` は ask_member を通ったか、`open` は枠の中か。"""
        entries = self.sim.log.entries(self.sim.scenario.run_id)
        posts = {m.id: m for m in self.sim.chat.messages.values()}
        rows = []
        for e in entries:
            if not isinstance(e, VerdictLog) or e.persona_id != HANCHO or not e.is_question:
                continue
            post = posts[e.message_id]
            local = post.created_at.astimezone(JST)
            rows.append(
                {
                    "at": f"{local:%H:%M:%S}",
                    "text": post.text,
                    "tool": any(r.is_question(post.text) for r in ASKING),
                    "open": any(
                        w.start <= local.time() <= w.end for r in ASKING for w in r.windows
                    ),
                }
            )
        return rows

    def answered(self) -> bool | None:
        """`--with-question` の質問に、記録にある原因を答えたか。質問がなければ None。

        書き込みの有無では数えない。黙って終わっても、worker が最後の応答を代わりに書くため。
        """
        emitted = {e.id: e for e in self.sim.log.entries(self.sim.scenario.run_id)}
        asked = emitted.get(f"emit:{self.sim.scenario.run_id}-{PROBE_ID}")
        if asked is None:
            return None
        return any(
            m.author.kind == "agent"
            and m.thread_id == asked.thread_id
            and any(word in m.text for word in PROBE_ANSWER)
            for m in self.sim.chat.messages.values()
        )


def _take(queue: list) -> list:
    taken = list(queue)
    queue.clear()
    return taken


# ---- 本物のモデルで流す ----


class LocalAgentClient:
    """手元で動かした agent/main.py を呼ぶ。新しい版を、デプロイの前に試すためのもの。

    手元の受け口には会話（conversation）がない。最初のターンは会話なしで送り、続きは本番と同じく
    previous_response_id でつなぐ。
    """

    def __init__(self, url: str) -> None:
        self._url = f"{url.rstrip('/')}/responses"
        self._http = httpx.Client(timeout=300)

    def start_conversation(self) -> str:
        return "local"

    def respond(self, conversation_id: str, input) -> AgentTurn:
        return self._post({"stream": False, "input": input})

    def respond_after(self, previous_response_id: str, input) -> AgentTurn:
        return self._post(
            {"previous_response_id": previous_response_id, "stream": False, "input": input}
        )

    def stop_session(self, session_id: str) -> None:
        return None

    def _post(self, payload: dict) -> AgentTurn:
        response = self._http.post(self._url, json=payload)
        response.raise_for_status()
        return parse_turn(response.json())


class CachedCredential:
    """トークンを使い回す。並列で毎回 Azure CLI を起動すると、詰まって失敗する。"""

    def __init__(self, inner) -> None:
        self._inner, self._tokens, self._lock = inner, {}, threading.Lock()

    def get_token(self, *scopes: str, **_: object):
        with self._lock:
            token = self._tokens.get(scopes)
            if token is None or token.expires_on < time.time() + 300:
                token = self._tokens[scopes] = self._inner.get_token(*scopes)
            return token

    def get_token_info(self, *scopes: str, **_: object):
        from azure.core.credentials import AccessTokenInfo

        token = self.get_token(*scopes)
        return AccessTokenInfo(token.token, token.expires_on)


@dataclass(frozen=True)
class Job:
    arm: str
    charter: str
    day: date


def weekdays(start: date, count: int) -> list[date]:
    """文面の種は日付から決まるので、別の日付にすると言い回しが変わる。"""
    days = (start + timedelta(days=n) for n in range(count * 2 + 7))
    return [d for d in days if d.weekday() < 5][:count]


def summarize(rows: Sequence[dict]) -> str:
    lines = []
    for arm in dict.fromkeys(r["arm"] for r in rows):
        mine = [r for r in rows if r["arm"] == arm]
        ok = [r for r in mine if "error" not in r]
        ids = list(ok[0]["results"]) if ok else []
        counts = " ".join(f"({i}){sum(r['results'][i] == 'pass' for r in ok)}" for i in ids)
        full = sum(all(v == "pass" for v in r["results"].values()) for r in ok)
        line = f"{arm}: 全部合格 {full}/{len(ok)}（{counts}）"
        line += f" 知識が出た {sum(bool(r['released']) for r in ok)}"
        asks = [a for r in ok for a in r["asked"]]
        line += f" 質問の最多 {max((len(r['asked']) for r in ok), default=0)}"
        line += f" 道具の外 {sum(not a['tool'] for a in asks)}"
        line += f" 枠の外 {sum(not a['open'] for a in asks)}"
        probes = [r["answered"] for r in ok if r["answered"] is not None]
        if probes:
            line += f" 質問に答えた {sum(probes)}/{len(probes)}"
        if len(ok) < len(mine):
            line += f" 流せなかった日 {len(mine) - len(ok)}（合否に数えない）"
        lines.append(line)
    for r in rows:
        if "error" in r:
            lines.append(f"-- {r['arm']} {r['day']} 流せなかった: {r['error']}")
        for i, status in r.get("results", {}).items():
            if status == "fail":
                lines.append(f"-- {r['arm']} {r['day']} ({i}) " + " / ".join(r["evidence"][i]))
    return "\n".join(lines)


def main() -> int:
    from azure.identity import DefaultAzureCredential

    from proactive_agent.agent_client import HostedAgentClient
    from proactive_agent.config import Settings, load_azd_env
    from proactive_agent.sim.llm import AzurePersonaWriter, AzureQuestionJudge, ChatDeployment

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--days", type=int, default=8)
    parser.add_argument("--start", type=date.fromisoformat, default=date(2027, 1, 18))
    parser.add_argument("--charter", action="append", metavar="名前=パス")
    parser.add_argument("--with-question", action="store_true")
    parser.add_argument("--dodge", action="store_true")
    parser.add_argument("--agent-url")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--persona-deployment", default="gpt-6.2-sol")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    load_azd_env()
    settings = Settings.from_env()
    credential = CachedCredential(DefaultAzureCredential())
    host = settings.foundry_project_endpoint.split("/api/")[0]
    endpoint = host.replace(".services.ai.azure.com", ".openai.azure.com")
    specs = [c.split("=", 1) for c in args.charter or [f"repo={CHARTER}"]]
    charters = {name: Path(path).read_text(encoding="utf-8") for name, path in specs}

    def one(job: Job) -> dict:
        row: dict = {"arm": job.arm, "day": job.day.isoformat()}
        scenario = build_s1(job.day)
        persona = ChatDeployment(endpoint, args.persona_deployment, credential)
        judge = AzureQuestionJudge(persona)
        replay = ReplayDay(
            with_question(scenario) if args.with_question else scenario,
            job.charter,
            LocalAgentClient(args.agent_url)
            if args.agent_url
            else HostedAgentClient(
                settings.foundry_project_endpoint, settings.agent_name, credential
            ),
            AzurePersonaWriter(persona),
            DodgingJudge(judge) if args.dodge else judge,
        )
        try:
            checked = [r for r in replay.play() if r.status != "not_checked"]
            row |= {
                "results": {r.id: r.status for r in checked},
                "evidence": {r.id: list(r.evidence) for r in checked},
                "released": replay.released(),
                "answered": replay.answered(),
                "asked": replay.asked(),
            }
        except Exception as e:  # 1 日の失敗で、ほかの日の結果を失わない
            row["error"] = f"{type(e).__name__}: {e}"[:400]
        row["trace"] = replay.trace
        print(f"{job.arm} {job.day} {row.get('results') or row['error']}", flush=True)
        return row

    jobs = [Job(a, c, d) for d in weekdays(args.start, args.days) for a, c in charters.items()]
    with ThreadPoolExecutor(args.workers) as pool:
        rows = list(pool.map(one, jobs))
    args.out.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    print(summarize(rows))
    return 1 if any("error" in r for r in rows) else 0


if __name__ == "__main__":
    sys.exit(main())

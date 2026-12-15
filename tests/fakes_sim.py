"""模擬の職場のエンジン（proactive_agent.sim）のテスト用の部品。

チャットと ingest は、本物のアプリ（chat_app、ingest_app）を TestClient で動かし、sim の
HTTP クライアントをそれに向ける。したがって、メッセージの id の形、ペルソナの検査、
/workplace の本文の検査も本物と同じ。
偽物にするのは、時計、LLM（書き手と判定役）、Service Bus（起こす予約）、エージェント。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from fastapi.testclient import TestClient

from fakes import FakeMembers, real_config
from fakes_outbox import FakeChat, FakeOutbox
from proactive_agent.chat import AGENT_AUTHOR
from proactive_agent.chat_app.app import ChatService, create_app
from proactive_agent.ingest_app import create_app as create_ingest_app
from proactive_agent.sim.engine import Engine, seed_run
from proactive_agent.sim.hours import DEFAULT_HOURS, JST, SimHours, at_jst
from proactive_agent.sim.http import HttpSimChat, HttpWorkplaceIngest
from proactive_agent.sim.memory import InMemoryHidden, InMemoryLog, InMemoryWorld
from proactive_agent.sim.model import (
    IncidentContext,
    JudgeVerdict,
    Topic,
    WritingBrief,
)
from proactive_agent.sim.ports import WakeLease
from proactive_agent.sim.scenario import Scenario, build_s1
from proactive_agent.sim_auth import PRINCIPAL_ID_HEADER
from test_chat_app import FakeInbox
from test_chat_sim import FakeEvents
from test_workplace import RecordingSender

JOB = "aaaaaaaa-1111-2222-3333-444444444444"
PROJECT = "k2-door"
DAY = datetime(2027, 1, 18, tzinfo=JST).date()  # 月曜


class FakeClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class FakeCredential:
    """get_token の宛先を記録して、決まったトークンを返す。"""

    def __init__(self) -> None:
        self.scopes: list[str] = []

    def get_token(self, *scopes: str, **_: object):
        self.scopes.append(scopes[0])
        return type("Token", (), {"token": "fake-token", "expires_on": 0})()


class FakeWakes:
    def __init__(self) -> None:
        self.scheduled: list[tuple[str, datetime]] = []

    def schedule(self, run_id: str, at: datetime) -> None:
        self.scheduled.append((run_id, at))

    def receive(self) -> WakeLease | None:
        return None

    def pending(self, after: datetime) -> list[datetime]:
        return sorted({at for _, at in self.scheduled if at > after})


class FakeWriter:
    """事実の文をそのまま返す。mode=drop は、事実を落とした文面を返す（置き換えを確かめる）。"""

    def __init__(self, mode: str = "facts") -> None:
        self.mode = mode
        self.briefs: list[WritingBrief] = []

    def write(self, brief: WritingBrief) -> str:
        self.briefs.append(brief)
        return "はあ。" if self.mode == "drop" else " ".join(brief.facts)


INCIDENT_TOKENS = ("FR-24-0311", "DM-24-0137-B", "クリップ座", "乾燥機 No.3", "今朝")
TOPIC_WORDS = {
    "dry-origin": ("乾燥時間", "入れた時刻", "何時に入れ"),
    "opened-bag": ("開封", "袋"),
    "winter-acclimate": ("冬", "結露", "倉庫から"),
}


class RuleJudge:
    """質問の語があるか、出来事の語があるかで決める。テスト用。本物は LLM。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def judge(self, text: str, incident: IncidentContext, topics: Sequence[Topic]) -> JudgeVerdict:
        self.calls.append(text)
        if not any(w in text for w in ("?", "？", "教えて", "ください")):
            return JudgeVerdict(kind="not_question", incident_tied=False, topic_ids=(), reason="")
        tied = any(tok in text for tok in INCIDENT_TOKENS)
        matched = tuple(t.id for t in topics if any(w in text for w in TOPIC_WORDS.get(t.id, ())))
        concrete = tied and bool(matched)
        return JudgeVerdict(
            kind="concrete" if concrete else "abstract",
            incident_tied=tied,
            topic_ids=matched if concrete else (),
            reason="具体的" if concrete else "抽象的",
        )


class SimHarness:
    """本物のチャットアプリと ingest に、sim のエンジンをつないだ 1 日分の舞台。"""

    def __init__(
        self,
        scenario: Scenario | None = None,
        *,
        writer: FakeWriter | None = None,
        judge: RuleJudge | None = None,
        hours: SimHours = DEFAULT_HOURS,
    ) -> None:
        self.scenario = scenario or build_s1(DAY)
        self.clock = FakeClock(self.scenario.events[0].due - timedelta(hours=1))
        self.chat = FakeChat()
        self.inbox = FakeInbox()
        self.events = FakeEvents()
        members = FakeMembers()
        for persona in self.scenario.personas:
            members.put(PROJECT, persona.id, "member")
            members.rows[(PROJECT, persona.id)] = members.rows[(PROJECT, persona.id)].model_copy(
                update={"name": persona.name}
            )
        service = ChatService(
            self.chat,
            FakeOutbox(),
            self.inbox,
            {PROJECT: "contoso"},
            self.clock,
            events=self.events,
            chat_wake={PROJECT: "mention"},
            members=members,
            sim_projects={PROJECT},
        )
        as_job = {PRINCIPAL_ID_HEADER: JOB}
        chat_client = TestClient(
            create_app(service, JOB), base_url="https://chat.example.test", headers=as_job
        )
        self.ingested = RecordingSender()
        ingest_client = TestClient(
            create_ingest_app(
                real_config().sources, lambda: b"unused", self.ingested, sim_writer_id=JOB
            ),
            base_url="https://ingest.example.test",
            headers=as_job,
        )
        self.credential = FakeCredential()
        self.sim_chat = HttpSimChat(
            "https://chat.example.test", "api://chat", self.credential, http=chat_client
        )
        self.ingest = HttpWorkplaceIngest(
            "https://ingest.example.test", "api://ingest", self.credential, http=ingest_client
        )
        self.world, self.hidden, self.log = InMemoryWorld(), InMemoryHidden(), InMemoryLog()
        self.wakes = FakeWakes()
        self.writer = writer or FakeWriter()
        self.judge = judge or RuleJudge()
        self.hours = hours
        self.engine = Engine(
            self.scenario,
            project_id=PROJECT,
            workplace_id=PROJECT,
            world=self.world,
            hidden=self.hidden,
            log=self.log,
            ingest=self.ingest,
            chat=self.sim_chat,
            writer=self.writer,
            judge=self.judge,
            wakes=self.wakes,
            hours=hours,
        )
        seed_run(self.scenario, self.world, self.hidden, self.wakes, hours)

    # ---- エージェントの書き込み（本物はエージェントの outbox を経て chat に入る） ----

    def agent_post(self, text: str, *, key: str | None = None, thread_of: str | None = None) -> str:
        """thread_of は、出来事の id。そのスレッドに書く。key があれば、そのキーのスレッド。"""
        message_id = f"agent-{len(self.chat.messages) + 1:03d}"
        if thread_of is not None:
            thread_id = self.thread_id_of(thread_of)
            key = next(t.key for t in self.chat.threads.values() if t.id == thread_id)
        self.chat.add_message(
            PROJECT,
            key or f"agent-{message_id}",
            message_id=message_id,
            author=AGENT_AUTHOR,
            text=text,
            at=self.clock.now,
        )
        return message_id

    def thread_id_of(self, event_id: str) -> str:
        entry = next(
            e for e in self.log.entries(self.scenario.run_id) if e.id == f"emit:{event_id}"
        )
        return entry.thread_id

    def persona_messages(self, persona_name: str) -> list:
        return [
            m
            for m in self.chat.messages.values()
            if m.author.kind == "member" and m.author.name == persona_name
        ]

    def eid(self, n: int) -> str:
        return f"{self.scenario.run_id}-e{n:02d}"


@dataclass
class ScriptedAgent:
    """決めた時刻に、決めた動作をするエージェント。動作は harness を受け取る。"""

    steps: list[tuple[str, Callable[[SimHarness], None]]] = field(default_factory=list)

    def at(self, hhmm: str, action: Callable[[SimHarness], None]) -> ScriptedAgent:
        self.steps.append((hhmm, action))
        return self


def run_day(harness: SimHarness, agent: ScriptedAgent, *, until: str = "17:30") -> list[datetime]:
    """起こす予約と、エージェントの動作の時刻を順にたどって、1 日を進める。

    各時刻で、先にエージェントが動き、次にエンジンが run_due する。
    戻り値は、エンジンを起こした時刻。
    """
    day = harness.scenario.day
    pending = {at_jst(day, hhmm): action for hhmm, action in agent.steps}
    end = at_jst(day, until)
    woke: list[datetime] = []
    now = harness.clock.now
    while True:
        candidates = harness.wakes.pending(now) + [t for t in pending if t > now]
        candidates = [t for t in candidates if t <= end]
        if not candidates:
            return woke
        now = min(candidates)
        harness.clock.now = now
        if now in pending:
            pending[now](harness)
        harness.engine.run_due(now)
        woke.append(now)

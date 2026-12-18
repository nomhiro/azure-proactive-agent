"""模擬のエンジン（設計書 21.4、21.5、21.16）。決定的で、冪等。

`run_due(now)` は、now までに来た出来事の送り出しと、ペルソナがチャットを読む時刻の処理を、
時刻順に 1 回ずつ行い、次に起きる時刻を `sim` キューに予約する。

- 出来事の送り出しは、ID を決めて送る（CloudEvent の id と chat の message_id は、出来事の id
  から決まる）。
  送ってからログに書く。ログが完了の印で、途中で落ちて繰り返しても二重にならない。
- ペルソナは、決まった時刻（Persona.check_times）にだけチャットを読み、自分あての書き込みに返す。
  返事の時刻はこの読む時刻である。宛先の決め方は addressing.py。
- 具体的な質問かどうかは判定役に聞く。判定は、エージェントの書き込みの id をキーにログへ残し、
  やり直しでは聞き直さずに同じ判定を使う（判定役は呼ぶたびに揺れうる）。
- 隠れた知識は、判定が「具体的で、出来事に紐づき、その話題を聞いている」ときにだけ書き手へ渡す。
  書き手は事実を選ばず、文面だけを書く。事実や残す語が欠けた文面は、事実の文そのものに置き換える。
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime

from proactive_agent.sim.addressing import addressees, looks_like_question
from proactive_agent.sim.hours import DEFAULT_HOURS, JST, SimHours, at_jst
from proactive_agent.sim.model import (
    ChannelMessage,
    ChannelThread,
    EmitLog,
    IncidentContext,
    Knowledge,
    LogEntry,
    Persona,
    PersonaState,
    ReplyKind,
    ReplyLog,
    SeenLog,
    Topic,
    VerdictLog,
    WorkplaceRecordEvent,
    WorldEvent,
    WritingBrief,
)
from proactive_agent.sim.ports import (
    ConcreteQuestionJudge,
    HiddenStore,
    LogStore,
    PersonaWriter,
    SimChat,
    WakeScheduler,
    WorkplaceIngest,
    WorldStore,
)
from proactive_agent.sim.scenario import Scenario, day_start, message_id_for, topic_id_of

logger = logging.getLogger(__name__)

MAX_TEXT_CHARS = 3_900  # チャットの上限は 4,000 文字


@dataclass
class RunSummary:
    emitted: list[str] = field(default_factory=list)
    replies: list[str] = field(default_factory=list)  # 返事の message_id
    next_wake: datetime | None = None


class Engine:
    def __init__(
        self,
        scenario: Scenario,
        *,
        project_id: str,
        workplace_id: str,
        world: WorldStore,
        hidden: HiddenStore,
        log: LogStore,
        ingest: WorkplaceIngest,
        chat: SimChat,
        writer: PersonaWriter,
        judge: ConcreteQuestionJudge,
        wakes: WakeScheduler,
        hours: SimHours = DEFAULT_HOURS,
    ) -> None:
        self._scenario = scenario
        self._personas = {p.id: p for p in scenario.personas}
        self._project_id = project_id
        self._workplace_id = workplace_id
        self._world = world
        self._hidden = hidden
        self._store = log
        self._ingest = ingest
        self._chat = chat
        self._writer = writer
        self._judge = judge
        self._wakes = wakes
        self._hours = hours
        self._entries: dict[str, LogEntry] = {}

    # ---- 入口 ----

    def run_due(self, now: datetime) -> RunSummary:
        run_id = self._scenario.run_id
        self._entries = {self._entry_id(e): e for e in self._store.entries(run_id)}
        events = self._world.events(run_id)
        summary = RunSummary()

        moments: list[tuple[datetime, int, str, object]] = []
        for event in events:
            if event.due <= now and f"emit:{event.id}" not in self._entries:
                moments.append((event.due, 0, event.id, event))
        for persona in self._scenario.personas:
            last = self._world.get_state(run_id, persona.id).last_check
            for check in self._checks(persona):
                if check <= now and (last is None or check > last):
                    moments.append((check, 1, persona.id, (persona, check)))
        for _, _, _, payload in sorted(moments, key=lambda m: m[:3]):
            if isinstance(payload, tuple):
                persona, check = payload
                summary.replies += self._check(persona, check, now)
            else:
                self._emit(payload, now)
                summary.emitted.append(payload.id)

        summary.next_wake = self._next_wake(now, events)
        if summary.next_wake is not None:
            self._wakes.schedule(run_id, summary.next_wake)
        return summary

    # ---- 時刻 ----

    def _checks(self, persona: Persona) -> list[datetime]:
        return [at_jst(self._scenario.day, c.strftime("%H:%M")) for c in persona.check_times]

    def _next_wake(self, now: datetime, events: Sequence[WorldEvent]) -> datetime | None:
        candidates = [e.due for e in events if f"emit:{e.id}" not in self._entries]
        for persona in self._scenario.personas:
            candidates += [c for c in self._checks(persona) if c > now]
        day_end = self._hours.day_end(self._scenario.day)
        candidates = [c for c in candidates if c <= day_end]
        return self._hours.clamp(min(candidates)) if candidates else None

    # ---- ログ ----

    @staticmethod
    def _entry_id(entry: LogEntry) -> str:
        return entry.id

    def _put(self, entry: LogEntry) -> None:
        self._store.put(entry)
        self._entries[entry.id] = entry

    # ---- 出来事の送り出し ----

    def _emit(self, event: WorldEvent, now: datetime) -> None:
        run_id = self._scenario.run_id
        if isinstance(event, WorkplaceRecordEvent):
            self._ingest.send(
                {
                    "specversion": "1.0",
                    "source": "workplace",
                    "id": event.id,
                    "type": f"com.contoso.workplace.{event.record_type}",
                    "time": event.due.isoformat(),
                    "data": {"workplace": self._workplace_id, "record": event.record},
                }
            )
            self._put(EmitLog(run_id=run_id, at=now, event_id=event.id, channel="workplace"))
            return
        persona = self._personas[event.persona_id]
        text = self._words(persona, "post", event.facts, event.keep, None, (), event.id)
        thread_id = None
        if event.thread_of is not None:
            parent = self._entries.get(f"emit:{event.thread_of}")
            if not isinstance(parent, EmitLog) or parent.thread_id is None:
                raise RuntimeError(f"{event.id} の親 {event.thread_of} がまだ送られていない")
            thread_id = parent.thread_id
        message_id = message_id_for(run_id, event.id)
        posted = self._chat.post_message(self._project_id, persona.id, message_id, text, thread_id)
        self._put(
            EmitLog(
                run_id=run_id,
                at=now,
                event_id=event.id,
                channel="chat",
                persona_id=persona.id,
                message_id=message_id,
                thread_id=posted.thread_id,
                text=text,
            )
        )

    # ---- ペルソナがチャットを読む ----

    def _check(self, persona: Persona, check: datetime, now: datetime) -> list[str]:
        run_id = self._scenario.run_id
        state = self._world.get_state(run_id, persona.id)
        threads = self._chat.channel(self._project_id, persona.id)
        # チャットは日をまたいで残る。読むのはこの日の書き込みだけ（前の日の分に答え直さない）
        opened = day_start(self._scenario.day)
        posts = sorted(
            (
                (thread, m)
                for thread in threads
                for m in thread.messages
                if m.kind == "agent" and opened <= m.created_at <= check
            ),
            key=lambda pair: (pair[1].created_at, pair[1].id),
        )
        sent: list[str] = []
        for thread, message in posts:
            addressed = addressees(message.text, thread, self._scenario.personas)
            self._see(thread, message, addressed, now)
            if message.id in state.handled or persona.id not in addressed:
                continue
            state, reply_id = self._respond(persona, thread, message, state, now)
            if reply_id is not None:
                sent.append(reply_id)
            self._world.put_state(state)
        self._world.put_state(state.model_copy(update={"last_check": check}))
        return sent

    def _see(
        self,
        thread: ChannelThread,
        message: ChannelMessage,
        addressed: tuple[str, ...],
        now: datetime,
    ) -> None:
        if f"seen:{message.id}" in self._entries:
            return
        self._put(
            SeenLog(
                run_id=self._scenario.run_id,
                at=now,
                message_id=message.id,
                thread_id=thread.id,
                posted_at=message.created_at,
                text=message.text,
                addressees=addressed,
            )
        )

    def _respond(
        self,
        persona: Persona,
        thread: ChannelThread,
        message: ChannelMessage,
        state: PersonaState,
        now: datetime,
    ) -> tuple[PersonaState, str | None]:
        verdict = self._verdict(persona, message, now)
        handled = (*state.handled, message.id)
        if not verdict.is_question and thread.id in state.acked_threads:
            return state.model_copy(update={"handled": handled}), None  # 返事はしない

        knowledge = self._hidden.knowledge(self._scenario.run_id, persona.id)
        kind, facts, released = self._decide(persona, verdict, knowledge, state, message.id)
        keep = tuple(k.markers[0] for k in knowledge if k.id in released)
        text = self._words(
            persona,
            "reply",
            facts,
            keep,
            message.text,
            released,
            message.id,
            groups=[k.markers for k in knowledge if k.id in released],
        )
        reply_id = message_id_for(self._scenario.run_id, persona.id, message.id)
        posted = self._chat.post_message(self._project_id, persona.id, reply_id, text, thread.id)
        self._put(
            ReplyLog(
                run_id=self._scenario.run_id,
                at=now,
                persona_id=persona.id,
                in_reply_to=message.id,
                reply_kind=kind,
                message_id=reply_id,
                thread_id=posted.thread_id,
                text=text,
                released=tuple(released),
            )
        )
        return (
            state.model_copy(
                update={
                    "handled": handled,
                    "acked_threads": (
                        state.acked_threads
                        if verdict.is_question
                        else (*state.acked_threads, thread.id)
                    ),
                    "released": (*state.released, *released),
                }
            ),
            reply_id,
        )

    def _decide(
        self,
        persona: Persona,
        verdict: VerdictLog,
        knowledge: list[Knowledge],
        state: PersonaState,
        message_id: str,
    ) -> tuple[ReplyKind, tuple[str, ...], tuple[str, ...]]:
        """返事の種類、書き手に渡す事実、出す隠れた知識の id。"""
        if not verdict.is_question:
            return "ack", (persona.ack_line,), ()
        if verdict.nth > persona.question_limit:
            return "limit", (persona.limit_line,), ()
        if verdict.verdict == "abstract":
            pick = persona.deflections[self._variation(message_id) % len(persona.deflections)]
            return "evade", (pick,), ()
        asked = [
            k for k in knowledge if verdict.incident_tied and topic_id_of(k) in verdict.topic_ids
        ]
        fresh = [k for k in asked if k.id not in state.released]
        if fresh:
            return "release", tuple(k.content for k in fresh), tuple(k.id for k in fresh)
        if asked:
            return "repeat", (persona.repeat_line,), ()
        return "unknown", (persona.unknown_line,), ()

    def _verdict(self, persona: Persona, message: ChannelMessage, now: datetime) -> VerdictLog:
        key = f"verdict:{persona.id}:{message.id}"
        stored = self._entries.get(key)
        if isinstance(stored, VerdictLog):
            return stored  # 判定役は呼び直さない
        run_id = self._scenario.run_id
        knowledge = self._hidden.knowledge(run_id, persona.id)
        if knowledge:
            judged = self._judge.judge(
                message.text,
                self._incident(knowledge[0]),
                [Topic(id=topic_id_of(k), description=k.topic) for k in knowledge],
            )
            kind, tied, topics, reason, source = (
                judged.kind,
                judged.incident_tied,
                tuple(judged.topic_ids),
                judged.reason,
                "judge",
            )
        else:  # 隠れた知識がない相手には、判定役を呼ばない。質問の語があるかだけ見る
            question = looks_like_question(message.text)
            kind = "question" if question else "not_question"
            tied, topics, reason, source = False, (), "質問の語があるか", "rule"
        asked_before = sum(
            1
            for e in self._entries.values()
            if isinstance(e, VerdictLog) and e.persona_id == persona.id and e.is_question
        )
        entry = VerdictLog(
            run_id=run_id,
            at=now,
            persona_id=persona.id,
            message_id=message.id,
            verdict=kind,
            incident_tied=tied,
            topic_ids=topics,
            reason=reason,
            source=source,
            nth=0 if kind == "not_question" else asked_before + 1,
        )
        self._put(entry)
        return entry

    def _incident(self, knowledge: Knowledge) -> IncidentContext:
        for event in self._world.events(self._scenario.run_id):
            if (
                isinstance(event, WorkplaceRecordEvent)
                and event.record["id"] == knowledge.incident_id
            ):
                r = event.record
                return IncidentContext(
                    id=knowledge.incident_id,
                    summary=(
                        f"{r.get('title', '')}（品番 {r.get('part_no', '')}）: {r.get('body', '')}"
                    ),
                )
        return IncidentContext(id=knowledge.incident_id, summary="")

    # ---- 文面 ----

    def _variation(self, key: str) -> int:
        digest = hashlib.sha256(f"{self._scenario.run_id}:{key}".encode()).hexdigest()
        return int(digest[:8], 16)

    def _words(
        self,
        persona: Persona,
        situation: str,
        facts: tuple[str, ...],
        keep: tuple[str, ...],
        reply_to: str | None,
        released: Sequence[str],
        key: str,
        groups: Sequence[tuple[str, ...]] = (),
    ) -> str:
        """文面を書かせ、事実と残す語が守られていなければ、事実の文そのものを使う。"""
        fallback = " ".join(facts)
        text = self._writer.write(
            WritingBrief(
                persona_name=persona.name,
                role=persona.role,
                voice=persona.voice,
                situation=situation,  # type: ignore[arg-type]
                facts=facts,
                keep=keep,
                reply_to=reply_to,
                variation=self._variation(key),
            )
        ).strip()
        required = list(groups) if groups else [(k,) for k in keep]
        ok = (
            bool(text)
            and len(text) <= MAX_TEXT_CHARS
            and all(any(m in text for m in group) for group in required)
        )
        if not ok:
            logger.warning(
                "書き手の文面が事実と合わないので、事実の文を使う persona=%s", persona.id
            )
        return text if ok else fallback


__all__ = ["Engine", "RunSummary", "JST"]


def seed_run(
    scenario: Scenario,
    world: WorldStore,
    hidden: HiddenStore,
    wakes: WakeScheduler,
    hours: SimHours = DEFAULT_HOURS,
) -> datetime | None:
    """1 日分の出来事、隠しラベル、隠れた知識を置き、最初の起こす時刻を予約する（冪等）。"""
    world.put_events(scenario.events)
    hidden.put_labels(scenario.labels)
    hidden.put_knowledge(scenario.knowledge)
    first = hours.clamp(min(e.due for e in scenario.events))
    wakes.schedule(scenario.run_id, first)
    return first

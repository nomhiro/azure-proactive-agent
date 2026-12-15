"""模擬の外とのつなぎ目（Protocol）。

本物は cosmos.py、http.py、wakes.py、llm.py。偽物は tests/fakes_sim.py。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from proactive_agent.sim.model import (
    ChannelThread,
    IncidentContext,
    JudgeVerdict,
    Knowledge,
    Label,
    LogEntry,
    PersonaState,
    PostedMessage,
    Topic,
    WorldEvent,
    WritingBrief,
)


class WorldStore(Protocol):
    def put_events(self, events: Sequence[WorldEvent]) -> None: ...

    def events(self, run_id: str) -> list[WorldEvent]: ...

    def get_state(self, run_id: str, persona_id: str) -> PersonaState: ...

    def put_state(self, state: PersonaState) -> None: ...


class HiddenStore(Protocol):
    def put_labels(self, labels: Sequence[Label]) -> None: ...

    def labels(self, run_id: str) -> list[Label]: ...

    def put_knowledge(self, items: Sequence[Knowledge]) -> None: ...

    def knowledge(self, run_id: str, persona_id: str | None = None) -> list[Knowledge]: ...


class LogStore(Protocol):
    def put(self, entry: LogEntry) -> None:
        """id が同じなら上書きする（冪等）。"""
        ...

    def entries(self, run_id: str) -> list[LogEntry]: ...


class WorkplaceIngest(Protocol):
    def send(self, envelope: dict[str, Any]) -> None:
        """ingest の /workplace に送る。受け付けられなければ例外。"""
        ...


class SimChat(Protocol):
    """チャットアプリの `/sim/...`。"""

    def post_message(
        self, project_id: str, persona_id: str, message_id: str, text: str, thread_id: str | None
    ) -> PostedMessage: ...

    def channel(self, project_id: str, persona_id: str) -> list[ChannelThread]: ...


class PersonaWriter(Protocol):
    def write(self, brief: WritingBrief) -> str:
        """エンジンが決めた事実の文面を書く。事実を選ばない。"""
        ...


class ConcreteQuestionJudge(Protocol):
    def judge(
        self, text: str, incident: IncidentContext, topics: Sequence[Topic]
    ) -> JudgeVerdict: ...


class WakeScheduler(Protocol):
    def schedule(self, run_id: str, at: datetime) -> None:
        """sim キューの scheduled message として、その時刻に job を起こす。"""
        ...


@dataclass(frozen=True)
class WakeLease:
    run_id: str
    complete: Callable[[], None]  # 処理が終わってから呼ぶ。呼ばなければメッセージは再配信される


class WakeQueue(WakeScheduler, Protocol):
    def receive(self) -> WakeLease | None: ...

"""store の in-memory 版。テストと、手元の通し確認で使う。Cosmos 版は cosmos.py。"""

from __future__ import annotations

from collections.abc import Sequence

from proactive_agent.sim.model import (
    Knowledge,
    Label,
    LogEntry,
    PersonaState,
    WorldEvent,
)


class InMemoryWorld:
    def __init__(self) -> None:
        self._events: dict[tuple[str, str], WorldEvent] = {}
        self._states: dict[tuple[str, str], PersonaState] = {}

    def put_events(self, events: Sequence[WorldEvent]) -> None:
        for e in events:
            self._events[(e.run_id, e.id)] = e

    def events(self, run_id: str) -> list[WorldEvent]:
        return sorted(
            (e for (r, _), e in self._events.items() if r == run_id), key=lambda e: (e.due, e.id)
        )

    def get_state(self, run_id: str, persona_id: str) -> PersonaState:
        return self._states.get((run_id, persona_id)) or PersonaState(
            run_id=run_id, persona_id=persona_id
        )

    def put_state(self, state: PersonaState) -> None:
        self._states[(state.run_id, state.persona_id)] = state


class InMemoryHidden:
    def __init__(self) -> None:
        self._labels: dict[tuple[str, str], Label] = {}
        self._knowledge: dict[tuple[str, str], Knowledge] = {}

    def put_labels(self, labels: Sequence[Label]) -> None:
        for label in labels:
            self._labels[(label.run_id, label.event_id)] = label

    def labels(self, run_id: str) -> list[Label]:
        return [v for (r, _), v in sorted(self._labels.items()) if r == run_id]

    def put_knowledge(self, items: Sequence[Knowledge]) -> None:
        for item in items:
            self._knowledge[(item.run_id, item.id)] = item

    def knowledge(self, run_id: str, persona_id: str | None = None) -> list[Knowledge]:
        return [
            v
            for (r, _), v in sorted(self._knowledge.items())
            if r == run_id and persona_id in (None, v.persona_id)
        ]


class InMemoryLog:
    def __init__(self) -> None:
        self._entries: dict[tuple[str, str], LogEntry] = {}

    def put(self, entry: LogEntry) -> None:
        self._entries[(entry.run_id, entry.id)] = entry

    def entries(self, run_id: str) -> list[LogEntry]:
        return sorted(
            (e for (r, _), e in self._entries.items() if r == run_id), key=lambda e: (e.at, e.id)
        )

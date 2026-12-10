"""テスト用の差し替え部品。Azure に出ずに run の振る舞いを確かめる。"""

from __future__ import annotations

from datetime import UTC, datetime

from proactive_agent.events import InboxEvent
from proactive_agent.turns import AgentTurn


class InMemoryStore:
    def __init__(self, files: dict[str, str] | None = None) -> None:
        self.files = dict(files or {})

    def get(self, name: str) -> str | None:
        return self.files.get(name)

    def put(self, name: str, content: str) -> None:
        self.files[name] = content

    def names(self, prefix: str) -> list[str]:
        return [n for n in self.files if n.startswith(prefix)]


class ScriptedAgent:
    """決めておいた応答を順に返す。受け取った入力と、止めた session を記録する。"""

    def __init__(self, turns: list[AgentTurn]) -> None:
        self._turns = list(turns)
        self.inputs: list[str | list[dict[str, str]]] = []
        self.stopped: list[str] = []

    def start_conversation(self) -> str:
        return "conv_test"

    def respond(self, conversation_id: str, input: str | list[dict[str, str]]) -> AgentTurn:
        assert conversation_id == "conv_test"
        self.inputs.append(input)
        return self._turns.pop(0)

    def stop_session(self, session_id: str) -> None:
        self.stopped.append(session_id)


def make_event(event_id: str, *, project_id: str = "demo", text: str | None = None) -> InboxEvent:
    return InboxEvent(
        event_id=event_id,
        tenant_id="contoso",
        project_id=project_id,
        kind="source",
        source="test",
        received_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
        text=text,
    )

"""テスト用の差し替え部品。Azure に出ずに run と Triage の振る舞いを確かめる。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from proactive_agent.console.samples import BY_KEY
from proactive_agent.events import InboxEvent
from proactive_agent.gateway import GatewayEvent
from proactive_agent.registry import Config, load_config
from proactive_agent.store import RunRecord
from proactive_agent.triage import (
    Decision,
    ModelVerdict,
    PendingEvent,
    TriageDecision,
    TriageDeps,
)
from proactive_agent.turns import AgentTurn

REPO_ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)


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


# ---- M2: Gateway と Triage の偽物 ----


def real_config() -> Config:
    """config/ の本物の YAML。ルールの書き間違いもテストで見つかるようにする。"""
    return load_config(REPO_ROOT / "config")


class FakeDecisions:
    def __init__(self) -> None:
        self.docs: dict[str, TriageDecision] = {}
        self.fail_replace_once = False

    def get(self, event_key: str, decision_id: str) -> TriageDecision | None:
        return self.docs.get(decision_id)

    def create(self, decision: TriageDecision) -> bool:
        if decision.id in self.docs:
            return False
        self.docs[decision.id] = decision
        return True

    def replace(self, decision: TriageDecision) -> None:
        if self.fail_replace_once:
            self.fail_replace_once = False
            raise RuntimeError("replace の前に落ちた")
        self.docs[decision.id] = decision


class FakePending:
    def __init__(self) -> None:
        self.items: dict[str, PendingEvent] = {}

    def upsert(self, item: PendingEvent) -> None:
        self.items[item.id] = item


class FakeInbox:
    """MessageId が同じものは、Service Bus の重複検出と同じく捨てる。"""

    def __init__(self) -> None:
        self.sent: list[InboxEvent] = []
        self.dropped_as_duplicate: list[InboxEvent] = []
        self.fail_next = False

    def send(self, event: InboxEvent) -> None:
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("inbox に送れない")
        if any(s.event_id == event.event_id for s in self.sent):
            self.dropped_as_duplicate.append(event)
            return
        self.sent.append(event)


@dataclass
class FakeModel:
    verdict: ModelVerdict = field(
        default_factory=lambda: ModelVerdict(
            "wake", {"wake": 0.83, "record": 0.16, "ignore": 0.01}, 0.74, "normal"
        )
    )
    calls: list[tuple[str, str]] = field(default_factory=list)

    def decide(self, summary: str, charter_excerpt: str) -> ModelVerdict:
        self.calls.append((summary, charter_excerpt))
        return self.verdict


def verdict(choice: Decision | None, wake: float, record: float, ignore: float) -> ModelVerdict:
    return ModelVerdict(choice, {"wake": wake, "record": record, "ignore": ignore}, 0.5, "normal")


@dataclass
class Harness:
    deps: TriageDeps
    decisions: FakeDecisions
    pending: FakePending
    inbox: FakeInbox
    model: FakeModel


def make_harness(model: FakeModel | None = None) -> Harness:
    decisions, pending, inbox = FakeDecisions(), FakePending(), FakeInbox()
    model = model or FakeModel()
    deps = TriageDeps(
        config=real_config(),
        decisions=decisions,
        pending=pending,
        inbox=inbox,
        model=model,
        charter=lambda tenant, project: f"charter of {tenant}/{project}",
        clock=lambda: NOW,
    )
    return Harness(deps, decisions, pending, inbox, model)


def github_event(
    sample_key: str, *, delivery_id: str = "d-1", repo: str | None = None
) -> GatewayEvent:
    """console/samples.py の雛形から、Ingest を通ったあとの GatewayEvent を作る。"""
    sample = BY_KEY[sample_key]
    payload = sample.build(repo or sample.repo)
    action = payload.get("action")
    event_type = f"com.github.{sample.event_name}" + (f".{action}" if action else "")
    return GatewayEvent(source="github", id=delivery_id, type=event_type, time=NOW, data=payload)


class FakeRuns:
    """run の記録の履歴。同じ id は最後の状態が残る（Cosmos DB の upsert と同じ）。"""

    def __init__(self, fail: bool = False) -> None:
        self.history: list[RunRecord] = []
        self.fail = fail

    def record(self, run: RunRecord) -> None:
        if self.fail:
            raise RuntimeError("Cosmos DB に書けない")
        self.history.append(run)

    @property
    def statuses(self) -> list[str]:
        return [r.status for r in self.history]

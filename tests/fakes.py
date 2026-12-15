"""テスト用の差し替え部品。Azure に出ずに run と Triage の振る舞いを確かめる。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from proactive_agent.approvals import ApprovalPolicy, Member, load_approvals
from proactive_agent.console.samples import BY_KEY
from proactive_agent.events import InboxEvent
from proactive_agent.gateway import GatewayEvent
from proactive_agent.github_target import GitHubScope
from proactive_agent.registry import Config, load_config, load_project_rules_file
from proactive_agent.rules import LastWake, ProjectRules, rules_version
from proactive_agent.store import RunRecord
from proactive_agent.timer_service import TimerService
from proactive_agent.timers import Timer, TimerConflict, TimerKind
from proactive_agent.tools import GATED_TOOLS
from proactive_agent.triage import (
    Decision,
    ModelVerdict,
    PendingEvent,
    TriageDecision,
    TriageDeps,
)
from proactive_agent.turns import AgentTurn
from proactive_agent.workplace import WorkplaceRecord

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
    """決めておいた応答を順に返す。受け取った入力と、止めた session を記録する。

    turns に例外を入れると、その順番の呼び出しで投げる（応答が failed だった場合など）。
    """

    def __init__(self, turns: list[AgentTurn | Exception]) -> None:
        self._turns = list(turns)
        self.inputs: list[str | list[dict[str, str]]] = []
        self.branches: list[tuple[str, list[dict[str, str]]]] = []  # 中断した応答からの再開
        self.stopped: list[str] = []
        self._issued = 0

    def start_conversation(self) -> str:
        return "conv_test"

    def _next(self) -> AgentTurn:
        """次の応答。response_id が無い応答には、通し番号の ID を付ける（鎖にするため）。"""
        turn = self._turns.pop(0)
        if isinstance(turn, Exception):
            raise turn
        if turn.response_id is None:
            turn = replace(turn, response_id=f"resp_auto_{self._issued}")
        self._issued += 1
        return turn

    def respond(self, conversation_id: str, input: str | list[dict[str, str]]) -> AgentTurn:
        assert conversation_id == "conv_test"
        self.inputs.append(input)
        return self._next()

    def respond_after(self, previous_response_id: str, input: list[dict[str, str]]) -> AgentTurn:
        self.branches.append((previous_response_id, input))
        return self._next()

    def stop_session(self, session_id: str) -> None:
        self.stopped.append(session_id)


# ---- M5: 承認の流れの偽物 ----

REPOS = frozenset({"contoso/demo-app"})  # テストのプロジェクト demo の担当の repo
SCOPE = GitHubScope(REPOS)  # sim（既定）。テストのプロジェクト demo の GitHub の範囲


def real_policy() -> ApprovalPolicy:
    """config/approvals.yaml の本物。書き間違いもテストで見つかるようにする。"""
    return load_approvals(REPO_ROOT / "config", GATED_TOOLS)


class FakeMembers:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], Member] = {}

    def put(self, project_id: str, member_id: str, *roles: str) -> None:
        self.rows[(project_id, member_id)] = Member(
            id=member_id, project_id=project_id, name=member_id, roles=list(roles), updated_at=NOW
        )

    def get(self, project_id: str, member_id: str) -> Member | None:
        return self.rows.get((project_id, member_id))


class FakeGitHub:
    """模擬の GitHub。call_id で「なければ作る」ので、同じ call_id の実行は1回だけ書く。"""

    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}
        self.calls: list[str] = []  # 実行の呼び出し（2回目以降を含む）
        self.fail_next = False

    def execute(self, call_id: str, tool: str, arguments: dict) -> str:
        self.calls.append(call_id)
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("GitHub に届かない")
        row = self.rows.setdefault(
            call_id, {"tool": tool, "arguments": arguments, "output": f"Done: {tool} {call_id}"}
        )
        return row["output"]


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


def seed_rules(name: str = "checkout-demo") -> ProjectRules:
    """demo/rules/<name>.yaml（seed の元）から作った、プロジェクトのルールの版。"""
    rules = load_project_rules_file(REPO_ROOT / "demo" / "rules" / f"{name}.yaml")
    return ProjectRules(name, rules_version(rules), tuple(rules))


class FakeProjectRules:
    """Triage が読むプロジェクトのルール。ないプロジェクトは、プロジェクトのルールなし。"""

    def __init__(self, *rules: ProjectRules) -> None:
        self.by_project = {r.project_id: r for r in rules}
        self.reads: list[str] = []

    def get(self, project_id: str) -> ProjectRules:
        self.reads.append(project_id)
        return self.by_project.get(project_id, ProjectRules(project_id, None))


class FakeArchive:
    def __init__(self) -> None:
        self.events: dict[str, GatewayEvent] = {}

    def add(self, event: GatewayEvent, at: datetime) -> None:
        self.events.setdefault(event.event_key, event)


class FakeWorkplace:
    """Cosmos DB の workplace と同じく、記録の id がキー。古いイベントで新しい写しを戻さない。"""

    def __init__(self) -> None:
        self.docs: dict[tuple[str, str], WorkplaceRecord] = {}
        self.writes = 0  # 書けた回数

    def upsert(self, record: WorkplaceRecord) -> bool:
        key = (record.workplace, record.id)
        if not record.supersedes(self.docs.get(key)):
            return False
        self.docs[key] = record
        self.writes += 1
        return True


class FakeCollapse:
    """Cosmos DB の collapse の状態と同じく、なければ作る、etag が合うときだけ置き換える。

    before_claim は、claim が etag を比べる直前に走る。別の Triage が先に書いた場面を作る。
    """

    def __init__(self) -> None:
        self.docs: dict[tuple[str, str, str], LastWake] = {}
        self._version = 0
        self.before_claim: Callable[[], None] | None = None
        self.claims = 0  # 書けた回数

    def _stamp(self, wake: LastWake) -> LastWake:
        self._version += 1
        return replace(wake, etag=f'"{self._version}"')

    def put(self, project_id: str, rule_id: str, key: str, wake: LastWake) -> None:
        """別の Triage が書いたことにする。"""
        self.docs[(project_id, rule_id, key)] = self._stamp(wake)

    def get(self, project_id: str, rule_id: str, key: str) -> LastWake | None:
        return self.docs.get((project_id, rule_id, key))

    def claim(
        self, project_id: str, rule_id: str, key: str, wake: LastWake, seen: LastWake | None
    ) -> bool:
        if self.before_claim is not None:
            hook, self.before_claim = self.before_claim, None
            hook()
        slot = (project_id, rule_id, key)
        stored = self.docs.get(slot)
        if (stored is None) != (seen is None) or (stored and stored.etag != seen.etag):
            return False
        self.docs[slot] = self._stamp(wake)
        self.claims += 1
        return True


class FakeDecisions:
    def __init__(self) -> None:
        self.docs: dict[str, TriageDecision] = {}
        self.fail_replace_once = False
        self.fail_create_once = False

    def get(self, event_key: str, decision_id: str) -> TriageDecision | None:
        return self.docs.get(decision_id)

    def create(self, decision: TriageDecision) -> bool:
        if self.fail_create_once:
            self.fail_create_once = False
            raise RuntimeError("create の前に落ちた")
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
    """Cosmos DB の pending と同じく、add は先にあるものを上書きしない。"""

    def __init__(self) -> None:
        self.items: dict[str, PendingEvent] = {}

    def add(self, item: PendingEvent) -> None:
        self.items.setdefault(item.id, item)

    def unread_for_brief(
        self, project_id: str, brief_event_id: str, limit: int
    ) -> list[PendingEvent]:
        found = [
            i
            for i in self.items.values()
            if i.project_id == project_id and i.read_by in (None, brief_event_id)
        ]
        return sorted(found, key=lambda i: (i.received_at, i.id))[:limit]

    def mark_read(self, items: Sequence[PendingEvent], brief_event_id: str, at: datetime) -> None:
        for item in items:
            self.items[item.id] = self.items[item.id].model_copy(
                update={"read_by": brief_event_id, "read_at": at}
            )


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
    rules: FakeProjectRules
    archive: FakeArchive
    collapse: FakeCollapse
    workplace: FakeWorkplace


def make_harness(model: FakeModel | None = None) -> Harness:
    decisions, pending, inbox = FakeDecisions(), FakePending(), FakeInbox()
    model = model or FakeModel()
    rules, archive, collapse = FakeProjectRules(seed_rules()), FakeArchive(), FakeCollapse()
    workplace = FakeWorkplace()
    deps = TriageDeps(
        config=real_config(),
        decisions=decisions,
        pending=pending,
        inbox=inbox,
        model=model,
        charter=lambda tenant, project: f"charter of {tenant}/{project}",
        rules=rules,
        archive=archive,
        collapse=collapse,
        workplace=workplace,
        clock=lambda: NOW,
    )
    return Harness(deps, decisions, pending, inbox, model, rules, archive, collapse, workplace)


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


# ---- M3: Timers の偽物 ----


class FakeTimerStore:
    """Cosmos DB の timers と同じく、etag が合うときだけ置き換える。"""

    def __init__(self) -> None:
        self.docs: dict[tuple[str, str], Timer] = {}
        self._version = 0
        self.conflicts_to_inject = (
            0  # 次の replace を、この回数だけ他者の更新とぶつかったことにする
        )

    def _stamp(self, timer: Timer) -> Timer:
        self._version += 1
        return timer.model_copy(update={"etag": f'"{self._version}"'})

    def get(self, project_id: str, timer_id: str) -> Timer | None:
        return self.docs.get((project_id, timer_id))

    def create(self, timer: Timer) -> Timer:
        key = (timer.project_id, timer.id)
        if key in self.docs:
            raise TimerConflict("すでにある")
        self.docs[key] = self._stamp(timer)
        return self.docs[key]

    def replace(self, timer: Timer) -> Timer:
        key = (timer.project_id, timer.id)
        stored = self.docs.get(key)
        if self.conflicts_to_inject > 0:
            self.conflicts_to_inject -= 1
            self.docs[key] = self._stamp(stored)  # 他者が書いた（etag だけ進む）
            raise TimerConflict("etag が合わない")
        if stored is None or stored.etag != timer.etag:
            raise TimerConflict("etag が合わない")
        self.docs[key] = self._stamp(timer)
        return self.docs[key]

    def list_for_project(self, project_id: str, kind: TimerKind) -> list[Timer]:
        return [t for t in self.docs.values() if t.project_id == project_id and t.kind == kind]

    def list_config_schedules(self) -> list[Timer]:
        return [t for t in self.docs.values() if t.created_by == "config"]

    def only(self) -> Timer:
        (timer,) = self.docs.values()
        return timer


class FakeScheduler:
    """Service Bus の scheduled message。予定の間は scheduled に、届いたら arrive で取り出す。"""

    def __init__(self) -> None:
        self.scheduled: dict[int, tuple[InboxEvent, datetime]] = {}
        self.cancelled: list[int] = []
        self._next_sequence = 100
        self.fail_cancel = False
        self.fail_schedule = False

    def schedule(self, event: InboxEvent, due_at: datetime) -> int:
        if self.fail_schedule:
            raise RuntimeError("Service Bus に届かない")
        self._next_sequence += 1
        self.scheduled[self._next_sequence] = (event, due_at)
        return self._next_sequence

    def cancel(self, sequence_number: int) -> None:
        if self.fail_cancel:
            raise RuntimeError("取り消せない")
        self.scheduled.pop(sequence_number, None)
        self.cancelled.append(sequence_number)

    def events(self) -> list[InboxEvent]:
        return [e for e, _ in self.scheduled.values()]

    def arrive(self, sequence_number: int | None = None) -> InboxEvent:
        """予定の時刻が来て届いたことにする（予定から外れる）。番号がなければ最初のもの。"""
        if sequence_number is None:
            sequence_number = min(self.scheduled)
        event, _ = self.scheduled.pop(sequence_number)
        return event


@dataclass
class TimerHarness:
    store: FakeTimerStore
    scheduler: FakeScheduler
    now: datetime
    service: TimerService = field(init=False)

    def __post_init__(self) -> None:
        self.service = TimerService(self.store, self.scheduler, clock=lambda: self.now)

    def advance(self, **delta) -> None:
        self.now = self.now + timedelta(**delta)


def make_timer_harness(now: datetime = NOW) -> TimerHarness:
    return TimerHarness(FakeTimerStore(), FakeScheduler(), now)

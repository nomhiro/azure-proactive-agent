"""単位 C の評価の実行（scripts/eval_run.py）のうち、Azure と GitHub に出ずに確かめられる部分。

Cosmos DB の代わりに小さな偽物を置き、判断ログから、受領証、run、投稿までたどる経路と、
静止を待つループ（合成への切り替えを含む）を動かす。GitHub への書き込みと Azure への接続は、
スモークで確かめる。
"""

import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from fakes import REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import eval_core as core  # noqa: E402
import eval_run  # noqa: E402

from proactive_agent.outbox import OutboxMessage, RunReceipt  # noqa: E402
from proactive_agent.store import RunRecord  # noqa: E402
from proactive_agent.triage import TriageDecision, inbox_event_id  # noqa: E402

T0 = datetime(2026, 12, 15, 1, 0, tzinfo=UTC)  # 月曜の日本時間 10:00
ISSUE = "nomhiro/proactive-agent-demo#12"


def decision(key: str, decision: str, *, event_type="com.github.issues.opened", subject=ISSUE):
    return TriageDecision(
        id=f"{key}:demo",
        event_key=key,
        project_id="demo",
        tenant_id="contoso",
        decision=decision,
        decided_by="model",
        ruleset_version="v",
        reason="r",
        status="delivered",
        sequence_number=1,
        event_type=event_type,
        subject=subject,
        received_at=T0,
        decided_at=T0 + timedelta(seconds=2),
    )


class World:
    """Cosmos DB の偽物。時間がたつと、判断、受領証、run、投稿が現れる。"""

    def __init__(self) -> None:
        self.decisions: list[TriageDecision] = []
        self.payloads: dict[str, dict] = {}
        self.receipts: list[RunReceipt] = []
        self.runs: list[RunRecord] = []
        self.messages: dict[str, OutboxMessage] = {}
        self.containers = SimpleNamespace(
            decisions=SimpleNamespace(
                for_project_since=lambda project, since: SimpleNamespace(items=self.decisions)
            ),
            archive=SimpleNamespace(get=lambda key: SimpleNamespace(data=self.payloads.get(key))),
            outbox=SimpleNamespace(
                receipts_for=self.receipts_for, get=lambda project, mid: self.messages.get(mid)
            ),
            runs=SimpleNamespace(
                for_event_keys=lambda keys: [r for r in self.runs if set(keys) & set(r.event_keys)],
                for_event_id_prefix=lambda project, prefix: [
                    r for r in self.runs if any(e.startswith(prefix) for e in r.event_ids)
                ],
            ),
        )

    def receipts_for(self, project, ids):
        return [r for r in self.receipts if set(ids) & set(r.event_ids)]

    def env(self) -> eval_run.Env:
        env = eval_run.Env.__new__(eval_run.Env)
        env.containers = self.containers
        env._facts = {}
        env.redact = core.Redactor(["山田 太郎"])
        return env

    def finish_run(self, keys: list[str], text: str, extra_ids=()) -> None:
        ids = [inbox_event_id(k, "demo") for k in keys]
        message = OutboxMessage(
            id="run1-01",
            tenant_id="contoso",
            project_id="demo",
            run_id="run1",
            seq=1,
            channel="chat",
            thread_key="th-demo",
            text=text,
            created_at=T0,
            status="sent",
        )
        self.messages[message.id] = message
        self.runs.append(
            RunRecord(
                id="run1",
                project_id="demo",
                tenant_id="contoso",
                event_ids=[*ids, *extra_ids],
                event_keys=keys,
                status="completed",
                started_at=T0,
                finished_at=T0 + timedelta(seconds=75),
                round_trips=3,
            )
        )
        self.receipts.append(
            RunReceipt(
                id="rcpt-run1",
                project_id="demo",
                run_id="run1",
                event_ids=[*ids, *extra_ids],
                outbox_ids=[message.id],
                created_at=T0,
            )
        )


ATTRIBUTION = core.Attribution(
    identity=[core.Match(subject=ISSUE)],
    primary=[core.Match(type="com.github.issues.opened", subject=ISSUE)],
)


# ---- 判断ログから投稿まで --------------------


def test_observe_follows_a_wake_event_to_its_run_and_post_and_hides_the_display_name():
    world = World()
    world.decisions = [decision("k1", "wake"), decision("other", "wake", subject="x#1")]
    world.finish_run(["k1"], "担当者がいません。山田 太郎 さんが報告")
    obs = eval_run.observe(world.env(), ATTRIBUTION, T0)
    assert [e.event_key for e in obs.events] == ["k1"]
    assert obs.events[0].primary
    assert obs.pending_wakes == 0
    assert [r.round_trips for r in obs.runs] == [3]
    assert obs.runs[0].seconds == 75
    assert [p.thread_key for p in obs.posts] == ["th-demo"]
    assert "山田" not in obs.posts[0].text
    assert "担当者がいません" in obs.posts[0].text


def test_a_wake_without_a_receipt_is_pending_and_has_no_posts():
    world = World()
    world.decisions = [decision("k1", "wake")]
    obs = eval_run.observe(world.env(), ATTRIBUTION, T0)
    assert obs.pending_wakes == 1
    assert obs.posts == []


def test_a_record_decision_needs_no_run():
    world = World()
    world.decisions = [decision("k1", "record")]
    obs = eval_run.observe(world.env(), ATTRIBUTION, T0)
    assert obs.pending_wakes == 0
    assert obs.runs == []
    assert obs.primary_seen


def test_a_run_bundle_with_another_event_is_flagged():
    world = World()
    world.decisions = [decision("k1", "wake")]
    world.finish_run(["k1"], "投稿", extra_ids=["fu-123:token"])
    obs = eval_run.observe(world.env(), ATTRIBUTION, T0)
    assert obs.runs[0].foreign_event_ids == ["fu-123:token"]


def test_a_chat_request_is_followed_through_its_message_id():
    world = World()
    message_id = "cm-1"
    world.finish_run([], "回答", extra_ids=[])
    world.receipts[0].event_ids.append(message_id)
    world.runs[0].event_ids.append(message_id)
    obs = eval_run.observe(
        world.env(), core.Attribution(identity=[], primary=[]), T0, [message_id], need_primary=False
    )
    assert obs.primary_seen
    assert obs.pending_wakes == 0
    assert [p.text for p in obs.posts] == ["回答"]
    pending = eval_run.observe(
        World().env(),
        core.Attribution(identity=[], primary=[]),
        T0,
        [message_id],
        need_primary=False,
    )
    assert pending.pending_wakes == 1


# ---- 静止を待つループ --------------------


class Clock:
    def __init__(self, world: World, steps: dict[int, callable]) -> None:
        self.now = 0.0
        self.polls = 0
        self.world = world
        self.steps = steps

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.polls += 1
        step = self.steps.get(self.polls)
        if step:
            step()


@pytest.fixture
def clock(monkeypatch):
    world = World()
    holder = SimpleNamespace(clock=None, world=world)

    def install(steps: dict[int, callable]) -> Clock:
        holder.clock = Clock(world, steps)
        monkeypatch.setattr(eval_run.time, "monotonic", holder.clock.monotonic)
        monkeypatch.setattr(eval_run.time, "sleep", holder.clock.sleep)
        monkeypatch.setattr(eval_run, "actions_active", lambda: False)
        return holder.clock

    holder.install = install
    return holder


def test_wait_settled_returns_after_the_wake_run_finishes_and_the_quiet_period(clock):
    world = clock.world
    c = clock.install(
        {
            1: lambda: world.decisions.append(decision("k1", "wake")),
            3: lambda: world.finish_run(["k1"], "投稿"),
        }
    )
    exe = eval_run.Exec(ATTRIBUTION, quiet=30, timeout_min=30)
    obs, verdict = eval_run.wait_settled(world.env(), exe, T0)
    assert verdict.kind == "settled"
    assert obs.pending_wakes == 0
    assert len(obs.posts) == 1
    # 受領証が出た 3 回目の確認から 30 秒（3 回分）あとまで待つ。すぐには返らない
    assert c.polls >= 6


def test_wait_settled_times_out_when_the_primary_event_never_comes(clock):
    clock.install({})
    exe = eval_run.Exec(ATTRIBUTION, quiet=30, timeout_min=2)
    obs, verdict = eval_run.wait_settled(clock.world.env(), exe, T0)
    assert verdict.kind == "timeout"
    assert not obs.primary_seen
    core_item = core.ItemState(id=1)
    core.apply_validity(
        core_item,
        core.load_script()[0],
        primary_seen=obs.primary_seen,
        pending_wakes=obs.pending_wakes,
        in_contact_hours=True,
    )
    assert core_item.triage_invalid  # 「起こさなかった」ではなく「測れなかった」


def test_wait_settled_switches_to_a_synthetic_event_once_when_the_real_one_never_comes(clock):
    world = clock.world
    sent = []

    def fallback():
        sent.append(1)
        world.decisions.append(
            decision("synthetic", "record", event_type="com.github.x", subject="s")
        )
        return [core.Match(event_key="synthetic")]

    clock.install({})
    exe = eval_run.Exec(
        ATTRIBUTION, quiet=20, timeout_min=30, fallback=fallback, fallback_after_min=5
    )
    obs, verdict = eval_run.wait_settled(world.env(), exe, T0)
    assert sent == [1]
    assert verdict.kind == "settled"
    assert [e.event_key for e in obs.events] == ["synthetic"]
    assert any("合成" in n for n in exe.notes)


# ---- 小さな部品 --------------------


def test_every_script_action_has_a_recipe_and_nothing_extra():
    actions = {s.action for s in core.load_script()}
    assert actions == set(eval_run.RECIPES)


def test_parse_items():
    assert eval_run.parse_items(None) is None
    assert eval_run.parse_items("1,5,8,22") == [1, 5, 8, 22]
    assert eval_run.parse_items("3-5,1,4") == [1, 3, 4, 5]


@pytest.mark.parametrize("label", ["R1", "r 1", "1r", "", "a" * 13, "r-1"])
def test_labels_unsafe_for_branches_and_thread_keys_are_refused(label):
    with pytest.raises(SystemExit):
        eval_run.valid_label(label)


def test_the_label_is_accepted_for_runs_and_the_smoke():
    assert eval_run.valid_label("r1") == "r1"
    assert eval_run.valid_label("smoke") == "smoke"


def test_the_window_is_weekdays_10_to_18_in_japan():
    mon = lambda h: datetime(2026, 12, 14, h - 9, 0, tzinfo=UTC)  # noqa: E731  日本時間 h 時
    assert not eval_run.in_window(mon(9))
    assert eval_run.in_window(mon(10))
    assert eval_run.in_window(mon(17))
    assert not eval_run.in_window(mon(18))
    saturday = datetime(2026, 12, 19, 3, 0, tzinfo=UTC)
    assert not eval_run.in_window(saturday)


def test_item_18_is_invalid_when_17_and_18_are_more_than_ten_minutes_apart():
    ctx = SimpleNamespace(state=core.new_state("r1", T0), remember=lambda k, v: None)
    ctx.state.context["ci_fail_at"] = T0.isoformat()
    item = ctx.state.item(18)
    late = core.EventFacts(
        event_key="k", event_type="t", received_at=T0 + timedelta(minutes=11), run_id=1
    )
    obs = SimpleNamespace(primary_facts=[late])
    eval_run.after_item(ctx, core.load_script()[17], item, obs)
    assert "10 分" in (item.triage_invalid or "")
    assert item.agent_invalid


def test_item_17_hands_the_failed_run_id_to_item_18():
    remembered = {}
    ctx = SimpleNamespace(remember=lambda k, v: remembered.update({k: v}))
    fact = core.EventFacts(event_key="k", event_type="t", received_at=T0, run_id=4242)
    eval_run.after_item(
        ctx, core.load_script()[16], core.ItemState(id=17), SimpleNamespace(primary_facts=[fact])
    )
    assert remembered["ci_fail_run_id"] == 4242

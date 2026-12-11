import json

import pytest

from fakes import InMemoryStore, TimerHarness, make_timer_harness
from fakes_outbox import FakeChat
from proactive_agent.memory import Memory, MemoryScope
from proactive_agent.tool_schemas import TOOL_SCHEMAS
from proactive_agent.tools import TOOLS, PostBuffer, ToolContext, execute
from proactive_agent.turns import ToolCall


def make_context(
    files: dict[str, str] | None = None,
    harness: TimerHarness | None = None,
    chat: FakeChat | None = None,
) -> ToolContext:
    memory = Memory(MemoryScope("contoso", "demo"), InMemoryStore(files))
    return ToolContext(
        memory, (harness or make_timer_harness()).service, chat or FakeChat(), PostBuffer()
    )


def run(name: str, args: dict | str, ctx: ToolContext) -> str:
    arguments = args if isinstance(args, str) else json.dumps(args)
    return execute(ToolCall("c1", name, arguments), ctx)


def test_every_declared_schema_has_a_handler_and_the_other_way_round():
    """hosted agent に宣言するツールと、worker が実行できるツールが食い違わない。"""
    assert TOOLS.keys() == TOOL_SCHEMAS.keys()


def test_read_write_list_round_trip():
    ctx = make_context()
    assert run("memory_write", {"path": "notes/a.md", "content": "x"}, ctx) == "notes/a.md を書いた"
    assert run("memory_read", {"path": "notes/a.md"}, ctx) == "x"
    assert json.loads(run("memory_list", {}, ctx)) == ["notes/a.md"]


def test_denied_write_returns_the_reason_to_the_model():
    ctx = make_context({"contoso/demo/charter.md": "原本"})
    result = run("memory_write", {"path": "charter.md", "content": "x"}, ctx)
    assert result.startswith("Error:")
    assert ctx.memory.read("charter.md") == "原本"


def test_path_outside_scope_returns_an_error_instead_of_raising():
    assert run("memory_read", {"path": "../x.md"}, make_context()).startswith("Error:")


def test_missing_file_returns_an_error():
    assert run("memory_read", {"path": "nope.md"}, make_context()).startswith("Error:")


def test_bad_arguments_return_an_error():
    ctx = make_context()
    assert run("memory_read", "not json", ctx).startswith("Error:")
    assert run("memory_read", "[1]", ctx).startswith("Error:")
    assert run("memory_read", {"path": 3}, ctx).startswith("Error:")
    assert run("memory_write", {"path": "a.md"}, ctx).startswith("Error:")


def test_unknown_tool_returns_an_error():
    assert run("send_message", {}, make_context()).startswith("Error:")


# ---- フォローアップ ----


def test_followup_set_list_cancel_round_trip():
    harness = make_timer_harness()
    ctx = make_context(harness=harness)

    result = json.loads(
        run("followup_set", {"due_at": "2026-12-11T18:30:00+09:00", "note": "PR #12 を見る"}, ctx)
    )
    assert result["due_at"] == "2026-12-11T09:30:00+00:00"  # UTC に直して返す
    listed = json.loads(run("followup_list", {}, ctx))
    assert listed == [
        {"timer_id": result["timer_id"], "due_at": result["due_at"], "note": "PR #12 を見る"}
    ]

    assert run("followup_cancel", {"timer_id": result["timer_id"]}, ctx).endswith("取り消した")
    assert json.loads(run("followup_list", {}, ctx)) == []
    assert harness.scheduler.scheduled == {}


def test_followup_is_created_in_the_runs_own_project_and_tenant():
    harness = make_timer_harness()
    ctx = make_context(harness=harness)
    run("followup_set", {"due_at": "2026-12-11T10:00:00+00:00", "note": "x"}, ctx)
    timer = harness.store.only()
    assert (timer.tenant_id, timer.project_id, timer.created_by) == ("contoso", "demo", "agent")


@pytest.mark.parametrize(
    "args",
    [
        {"due_at": "あした", "note": "x"},
        {"due_at": "2026-12-11T10:00:00", "note": "x"},  # オフセットなし
        {"due_at": "2026-12-11T09:00:30+00:00", "note": "x"},  # 1分より近い
        {"due_at": "2027-06-01T00:00:00+00:00", "note": "x"},  # 30日より先
        {"due_at": "2026-12-11T10:00:00+00:00"},
        {"due_at": "2026-12-11T10:00:00+00:00", "note": ""},
        {"due_at": 5, "note": "x"},
    ],
)
def test_bad_followup_arguments_return_the_reason_and_arm_nothing(args: dict):
    harness = make_timer_harness()
    assert run("followup_set", args, make_context(harness=harness)).startswith("Error:")
    assert harness.scheduler.scheduled == {} and harness.store.docs == {}


def test_followup_cancel_of_an_unknown_id_returns_an_error():
    assert run("followup_cancel", {"timer_id": "fu-nope"}, make_context()).startswith("Error:")

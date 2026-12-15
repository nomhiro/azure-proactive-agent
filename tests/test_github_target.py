"""GitHub の実行先をプロジェクトごとに決める（M7 の単位 A1、設計書 20章）。

見るのは外から見えること。sim のプロジェクトは本物の GitHub を呼ばない。live のプロジェクトは、
設定がなければ承認カードの前に止まる。許可していないログインは、カードを作る前にモデルへ返す。
"""

import json
from dataclasses import replace
from datetime import timedelta

import pytest

from fakes import (
    NOW,
    REPO_ROOT,
    FakeGitHub,
    FakeMembers,
    FakeRuns,
    InMemoryStore,
    ScriptedAgent,
    make_timer_harness,
)
from fakes_outbox import FakeChat, FakeMessage, FakeOutbox, FakeReceiver
from proactive_agent import worker
from proactive_agent.github_read import GitHubReader
from proactive_agent.github_target import (
    NO_GITHUB,
    GitHubNotConfigured,
    GitHubScope,
    GitHubTargetError,
    RoutingGitHubWriter,
    mentions_in,
    scopes_by_project,
)
from proactive_agent.memory import Memory, MemoryScope
from proactive_agent.registry import load_config
from proactive_agent.rules import Assignment
from proactive_agent.schedules import Schedules, ScheduleSpec
from proactive_agent.tools import PostBuffer, ToolContext, prepare_gated
from proactive_agent.turns import NeedsTools, ToolCall
from test_worker import make_deps

CONFIG = REPO_ROOT / "config"


def assignment(project: str, repos: list[str], **extra) -> Assignment:
    return Assignment(
        assignment_id=f"a-{project}",
        tenant_id="contoso",
        project_id=project,
        source="github",
        repos=repos,
        **extra,
    )


LIVE = assignment("demo", ["nomhiro/demo-repo"], github="live", allowed_logins=["Nomhiro"])
SIM = assignment("checkout-demo", ["contoso/checkout-web"])


class SpyReadApi:
    """GitHub の読み取り。呼ばれたら記録する（sim のプロジェクトでは 0 回のはず）。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def get(self, repo: str, path: str, params: dict | None = None):
        self.calls.append(path)
        return []

    def job_log(self, repo: str, job_id: int) -> str:
        self.calls.append(f"log:{job_id}")
        return ""


class SpyLive:
    """live の書き込み。呼ばれたら記録する。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def execute(self, call_id: str, tool: str, arguments: dict) -> str:
        self.calls.append(call_id)
        return "live"


def tool_context(scope: GitHubScope) -> ToolContext:
    memory = Memory(MemoryScope("contoso", "demo"), InMemoryStore())
    return ToolContext(memory, make_timer_harness().service, FakeChat(), PostBuffer(), scope)


def gated(name: str, args: dict, ctx: ToolContext) -> str | object:
    call = ToolCall("c1", name, json.dumps({"thread_key": "t1", **args}))
    return prepare_gated(call, ctx)


# ---- 担当割り当て ----


def test_only_the_demo_project_is_live_in_the_repo_config():
    """live の担当は demo だけ（20.5、20.9）。ほかは模擬のまま、本物の GitHub を呼ばない。"""
    config = load_config(CONFIG)
    live = {a.project_id for a in config.assignments if a.github == "live"}
    assert live == {"demo"}


def test_assignment_defaults_to_sim_and_live_needs_allowed_logins():
    assert SIM.github == "sim"
    with pytest.raises(ValueError, match="allowed_logins"):
        assignment("demo", ["a/b"], github="live")


def test_scopes_are_built_per_project_and_logins_are_lowercased_for_live_only():
    scopes = scopes_by_project([SIM, LIVE])
    assert scopes["checkout-demo"] == GitHubScope(frozenset({"contoso/checkout-web"}), "sim")
    assert scopes["demo"].allowed_logins == frozenset({"nomhiro"})
    assert scopes["demo"].target == "live" and not scopes["demo"].live_ready


def test_one_project_cannot_mix_targets_and_one_repo_cannot_have_two_targets():
    with pytest.raises(ValueError, match="揃っていない"):
        scopes_by_project([LIVE, assignment("demo", ["nomhiro/other"])])
    clash = assignment("other", ["Contoso/Checkout-Web"], github="live", allowed_logins=["x"])
    with pytest.raises(ValueError, match="実行先の違う"):
        scopes_by_project([SIM, clash])
    # 同じ実行先なら、repo が2つのプロジェクトに届いてよい（Triage のルーティングの仕様）
    assert set(scopes_by_project([SIM, assignment("other", ["contoso/checkout-web"])])) == {
        "checkout-demo",
        "other",
    }


# ---- 書き込みの経路 ----


def test_writer_sends_sim_repos_to_the_simulation_and_never_to_live():
    sim, live = FakeGitHub(), SpyLive()
    writer = RoutingGitHubWriter(scopes_by_project([SIM, LIVE]), sim, live)
    out = writer.execute("g1", "github_comment", {"repo": "contoso/checkout-web", "number": 1})
    assert out == "Done: github_comment g1" and sim.calls == ["g1"] and live.calls == []


def test_writer_sends_live_repos_to_live_only():
    sim, live = FakeGitHub(), SpyLive()
    writer = RoutingGitHubWriter(scopes_by_project([SIM, LIVE]), sim, live)
    assert writer.execute("g2", "github_comment", {"repo": "nomhiro/Demo-Repo"}) == "live"
    assert sim.calls == [] and live.calls == ["g2"]


def test_writer_without_a_live_writer_refuses_live_repos_and_writes_nothing():
    sim = FakeGitHub()
    writer = RoutingGitHubWriter(scopes_by_project([SIM, LIVE]), sim)
    with pytest.raises(GitHubNotConfigured):
        writer.execute("g2", "github_comment", {"repo": "nomhiro/demo-repo"})
    assert sim.calls == []


def test_writer_refuses_a_repo_with_no_assignment_instead_of_guessing():
    sim, live = FakeGitHub(), SpyLive()
    writer = RoutingGitHubWriter(scopes_by_project([SIM]), sim, live)
    with pytest.raises(GitHubTargetError):
        writer.execute("g3", "github_comment", {"repo": "someone/else"})
    assert sim.calls == [] and live.calls == []


# ---- ツールの検証（カードの前） ----


def test_live_project_without_live_setup_stops_before_a_card():
    ctx = tool_context(scopes_by_project([LIVE])["demo"])
    result = gated(
        "github_comment", {"repo": "nomhiro/demo-repo", "number": 1, "body": "こんにちは"}, ctx
    )
    assert (
        isinstance(result, str) and result.startswith("Error:") and "書き込みの設定がない" in result
    )


def test_live_project_with_setup_accepts_an_allowed_assignee_and_refuses_others():
    scope = replace(scopes_by_project([LIVE])["demo"], live_ready=True)
    ctx = tool_context(scope)
    base = {"repo": "nomhiro/demo-repo", "number": 3}
    ok = gated("github_set_assignees", {**base, "assignees": ["NomHiro"]}, ctx)
    assert not isinstance(ok, str)
    bad = gated("github_set_assignees", {**base, "assignees": ["nomhiro", "example-sato"]}, ctx)
    assert isinstance(bad, str) and "example-sato" in bad and "許可されていない" in bad


@pytest.mark.parametrize(
    ("body", "refused"),
    [
        ("@nomhiro 見てください", False),
        ("見てください @example-sato", True),
        ("(@Nomhiro) と @example-sato/team", True),
        ("連絡は someone@example.com へ", False),
        ("path/@example-sato/pkg", True),
        ("x.@example-sato", True),
        ("-@example-sato", True),
        ("@@example-sato", True),
    ],
)
def test_comment_mentions_are_checked_against_the_allowed_logins(body: str, refused: bool):
    scope = replace(scopes_by_project([LIVE])["demo"], live_ready=True)
    result = gated(
        "github_comment",
        {"repo": "nomhiro/demo-repo", "number": 1, "body": body},
        tool_context(scope),
    )
    assert isinstance(result, str) is refused


def test_mentions_in_reads_user_and_team_mentions_only():
    assert mentions_in("@a と @b-c と x@d.example と @org/team-1") == ["a", "b-c", "org/team-1"]


def test_sim_project_has_no_login_restriction_and_keeps_writing_to_the_simulation():
    ctx = tool_context(scopes_by_project([SIM])["checkout-demo"])
    result = gated(
        "github_comment",
        {"repo": "contoso/checkout-web", "number": 1, "body": "@example-sato お願いします"},
        ctx,
    )
    assert not isinstance(result, str)


def test_a_project_without_a_github_assignment_cannot_write():
    result = gated(
        "github_comment",
        {"repo": "contoso/checkout-web", "number": 1, "body": "x"},
        tool_context(NO_GITHUB),
    )
    assert isinstance(result, str) and "担当ではない" in result


# ---- 読み取りの入口（A2 の読み取りのツールが必ず通る） ----


def test_read_entry_refuses_sim_and_unconfigured_live_and_allows_ready_live():
    assert "模擬" in (GitHubScope(frozenset({"a/b"}), "sim").refusal_for_read() or "")
    assert NO_GITHUB.refusal_for_read() is not None
    live = scopes_by_project([LIVE])["demo"]
    assert "読み取りの設定がない" in (live.refusal_for_read() or "")
    assert replace(live, live_ready=True).refusal_for_read() is None


# ---- sim の担当（checkout-demo）の朝の brief。config から外した（2026-12-15）ので、ここで置く ----


def test_checkout_demo_brief_runs_tools_with_the_repo_config_and_never_reaches_live():
    config = load_config(CONFIG)
    scopes = scopes_by_project(config.assignments)
    spec = ScheduleSpec(
        tenant_id="contoso",
        project_id="checkout-demo",
        schedule_id="morning-brief",
        cron="0 9 * * 1-5",
        timezone="Asia/Tokyo",
        include_pending=True,
        note="Morning brief.",
    )
    assert scopes["checkout-demo"].target == "sim"

    harness = make_timer_harness()
    harness.service.sync([spec])
    harness.now = harness.store.only().armed_due_at + timedelta(seconds=5)
    event = harness.scheduler.arrive()
    message = FakeMessage(event.event_id, [event.model_dump_json().encode()])

    sim, live, outbox, read_api = FakeGitHub(), SpyLive(), FakeOutbox(), SpyReadApi()
    store = InMemoryStore({"contoso/checkout-demo/charter.md": "# 目的\n決済画面の移行"})
    args = {"repo": "contoso/checkout-web", "number": 142, "body": "レビューをお願いします"}
    agent = ScriptedAgent(
        [
            NeedsTools(
                (
                    ToolCall("c1", "memory_read", json.dumps({"path": "charter.md"})),
                    ToolCall("c2", "list_threads", "{}"),
                    ToolCall(
                        "c3",
                        "post_message",
                        json.dumps({"thread_key": "brief", "text": "朝の brief です"}),
                    ),
                    ToolCall("c4", "github_comment", json.dumps({**args, "thread_key": "pr-142"})),
                    # GitHub の読み取りのツール。sim の担当なので、読まずに断る（A2）
                    ToolCall("c5", "github_list_pulls", json.dumps({"repo": args["repo"]})),
                ),
                "s1",
                "resp_1",
            )
        ]
    )
    base = make_deps(agent, FakeRuns(), timers=harness, outbox=outbox, members=FakeMembers())
    deps = replace(
        base,
        store=store,
        schedules=Schedules([spec], {"checkout-demo": "Asia/Tokyo"}),
        github=RoutingGitHubWriter(scopes, sim, live),
        github_scopes=scopes,
        github_reader=GitHubReader(read_api),
        clock=lambda: NOW,
    )
    receiver = FakeReceiver()

    worker._handle(receiver, "checkout-demo", [message], deps)

    assert receiver.settled == {message.message_id: "complete"}
    (suspension,) = outbox.suspensions.values()
    assert [c.tool for c in suspension.calls] == ["github_comment"]
    assert json.loads(suspension.calls[0].arguments)["repo"] == "contoso/checkout-web"
    assert [o["call_id"] for o in suspension.ready_outputs] == ["c1", "c2", "c3", "c5"]
    refused = suspension.ready_outputs[-1]["output"]
    assert refused.startswith("Error:") and "模擬（sim）" in refused
    assert "繰り返し呼ばない" in refused
    assert read_api.calls == []  # 本物の GitHub を読む経路に、1回も入らない
    assert "目的" in json.dumps(suspension.ready_outputs, ensure_ascii=False)
    texts = [m.text for m in outbox.rows.values() if m.approval is None]
    assert texts == ["朝の brief です"]
    assert sim.calls == [] and live.calls == []  # 承認の前は、どちらにも書かない

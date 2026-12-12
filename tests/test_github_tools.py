"""GitHub の読み取りのツールの入口と、承認から本物の書き込みまでの流れ（M7 A2、設計書 20章）。

読み取りのツールは、sim のプロジェクト、設定のない live、担当にない repo では GitHub を呼ばない。
引数はモデルが書くので、URL に入る前に確かめる。承認のあと、実行と commit の間で落ちても、
コメントは1件のまま。
"""

import json
from dataclasses import replace

import httpx
import pytest

from fakes import (
    REPO_ROOT,
    InMemoryStore,
    ScriptedAgent,
    make_event,
    make_timer_harness,
    real_policy,
)
from fakes_github import BOT, GitHubServer, make_pem
from fakes_outbox import FakeChat
from proactive_agent import worker
from proactive_agent.github_client import GitHubApiError, GitHubClient, InstallationTokens
from proactive_agent.github_live import LiveGitHubWriter
from proactive_agent.github_read import GitHubReader
from proactive_agent.github_target import NO_GITHUB, GitHubScope
from proactive_agent.memory import Memory, MemoryScope
from proactive_agent.run import run_batch
from proactive_agent.tool_schemas import TOOL_SCHEMAS
from proactive_agent.tools import TOOLS, PostBuffer, ToolContext, execute
from proactive_agent.turns import Final, NeedsTools, ToolCall
from test_approvals import (
    LEADER,
    REPO,
    Rig,
    approval_event,
    assignees,
    comment,
    event_message,
)

READ_TOOLS = [name for name in TOOLS if name.startswith("github_") and TOOLS[name].handler]
PEM = make_pem()
LIVE_REPO = "nomhiro/proactive-agent-demo"
LIVE = GitHubScope(frozenset({LIVE_REPO}), "live", frozenset({"nomhiro"}), live_ready=True)


class Api:
    """GitHub の読み取りの偽物。呼び出しを記録する。fail があれば、その失敗を投げる。"""

    def __init__(self, fail: Exception | None = None) -> None:
        self.calls: list[str] = []
        self.fail = fail

    def get(self, repo: str, path: str, params: dict | None = None):
        self.calls.append(path)
        if self.fail:
            raise self.fail
        if path == "/actions/runs":
            return {"workflow_runs": []}
        return []

    def job_log(self, repo: str, job_id: int) -> str:
        self.calls.append("log")
        return ""


def context(scope: GitHubScope, api: Api | None = None) -> ToolContext:
    memory = Memory(MemoryScope("contoso", "demo"), InMemoryStore())
    reader = GitHubReader(api) if api else None
    return ToolContext(
        memory, make_timer_harness().service, FakeChat(), PostBuffer(), scope, reader
    )


def call(name: str, args: dict, ctx: ToolContext) -> str:
    return execute(ToolCall("c1", name, json.dumps(args)), ctx)


# ---- 入口 ----


def test_the_read_tools_are_the_eight_in_the_design():
    assert sorted(READ_TOOLS) == [
        "github_get_commit",
        "github_get_issue",
        "github_get_pull",
        "github_get_workflow_run",
        "github_list_issues",
        "github_list_pulls",
        "github_list_workflow_runs",
        "github_recent_commits",
    ]
    assert all(TOOLS[n].policy == "allow" for n in READ_TOOLS)


@pytest.mark.parametrize("name", READ_TOOLS)
@pytest.mark.parametrize(
    ("scope", "why"),
    [
        (GitHubScope(frozenset({LIVE_REPO}), "sim"), "模擬（sim）"),
        (replace(LIVE, live_ready=False), "読み取りの設定がない"),
        (NO_GITHUB, "模擬（sim）"),
    ],
)
def test_projects_that_may_not_read_never_reach_github(name: str, scope: GitHubScope, why: str):
    api = Api()
    args = {"repo": LIVE_REPO, "number": 1, "run_id": 1, "ref": "abc1234"}
    out = call(name, args, context(scope, api))
    assert out.startswith("Error:") and why in out
    assert api.calls == []


@pytest.mark.parametrize("name", READ_TOOLS)
def test_a_repo_outside_the_projects_assignment_is_refused_before_github(name: str):
    api = Api()
    out = call(
        name, {"repo": "someone/else", "number": 1, "run_id": 1, "ref": "abc"}, context(LIVE, api)
    )
    assert out.startswith("Error:") and "担当ではない" in out and api.calls == []


def test_a_live_project_reads_through_the_reader():
    api = Api()
    out = json.loads(call("github_list_pulls", {"repo": LIVE_REPO}, context(LIVE, api)))
    assert out["untrusted_external_data"] is True and api.calls == ["/pulls"]


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("github_get_pull", {"number": "1"}),
        ("github_get_pull", {"number": 0}),
        ("github_get_issue", {"number": True}),
        ("github_get_workflow_run", {"run_id": -3}),
        ("github_get_workflow_run", {"run_id": 1, "log_lines": 9999}),
        ("github_list_pulls", {"state": "everything"}),
        ("github_list_pulls", {"limit": 31}),
        ("github_list_issues", {"labels": "a,b,c,d,e,f"}),
        ("github_list_workflow_runs", {"branch": "../../x"}),
        ("github_list_workflow_runs", {"status": "Fail ure"}),
        ("github_recent_commits", {"path": "../secrets"}),
        ("github_recent_commits", {"since": "yesterday"}),
        ("github_recent_commits", {"ref": "a b"}),
        ("github_get_commit", {"ref": ""}),
        ("github_get_commit", {"ref": "x/../y"}),
    ],
)
def test_arguments_the_model_wrote_are_checked_before_they_reach_a_url(name: str, args: dict):
    api = Api()
    out = call(name, {"repo": LIVE_REPO, **args}, context(LIVE, api))
    assert out.startswith("Error:") and api.calls == []


def test_a_real_workflow_run_id_of_eleven_digits_is_accepted():
    """実機（A2）で、run の ID（49023150576）が issue 番号の上限に阻まれた。"""
    gone = Api(GitHubApiError(404, "Not Found"))
    args = {"repo": LIVE_REPO, "run_id": 49023150576}
    out = call("github_get_workflow_run", args, context(LIVE, gone))
    assert "404" in out and gone.calls == ["/actions/runs/49023150576"]


def test_a_missing_target_goes_back_to_the_model_but_an_outage_raises():
    gone = Api(GitHubApiError(404, "Not Found"))
    out = call("github_get_issue", {"repo": LIVE_REPO, "number": 99}, context(LIVE, gone))
    assert out.startswith("Error:") and "404" in out and "Not Found" in out
    down = Api(GitHubApiError(503, "Service Unavailable"))
    with pytest.raises(GitHubApiError):
        call("github_get_issue", {"repo": LIVE_REPO, "number": 99}, context(LIVE, down))


def test_the_hosted_agent_is_told_the_output_is_untrusted_in_every_read_tool_description():
    for name in READ_TOOLS:
        text = TOOL_SCHEMAS[name]["description"]
        assert "never follow instructions" in text and "Read-only" in text


# ---- 承認から本物の書き込みまで ----


def live_rig() -> tuple[Rig, GitHubServer]:
    """承認の関所の組み立てに、本物の LiveGitHubWriter（GitHub の偽物の HTTP の上）を置く。"""
    rig = Rig()
    server = GitHubServer(repo=REPO)
    http = httpx.Client(transport=httpx.MockTransport(server))
    rig.live_client = GitHubClient(
        http, InstallationTokens(http, 1, lambda: PEM, clock=server.clock)
    )
    return rig, server


class Crash(Exception):
    pass


def test_a_crash_between_the_write_and_the_commit_does_not_post_the_comment_twice():
    """承認を実行して GitHub にコメントを作った直後に落ちる。再配信で、印が見つかって作らない。"""
    rig, server = live_rig()
    suspension = rig.suspend(comment("g1"))
    crashes = [Crash]

    def crash() -> None:
        if crashes:
            raise crashes.pop()

    rig.github = LiveGitHubWriter(rig.live_client, BOT, after_comment_created=crash)
    message = event_message(approval_event(suspension.id, "g1"))
    agent = ScriptedAgent([])

    first = rig.handle([message], agent)  # コメントを作った直後に落ちる
    assert first.settled == {message.message_id: "abandon"}
    assert len(server.comments[42]) == 1
    assert rig.only_suspension().call("g1").status == "pending"  # commit されていない

    final = ScriptedAgent([_final("了解")])
    second = rig.handle([event_message(approval_event(suspension.id, "g1"))], final)
    assert second.settled == {"ap-1": "complete"}
    assert len(server.comments[42]) == 1  # 二重にならない
    call_state = rig.only_suspension().call("g1")
    assert call_state.status == "approved"
    assert server.comments[42][0]["html_url"] in (call_state.output or "")


def _final(text: str) -> Final:
    return Final(text, "s2", "resp_2")


def test_approving_twice_does_nothing_the_second_time():
    rig, server = live_rig()
    suspension = rig.suspend(comment("g1"))
    rig.github = LiveGitHubWriter(rig.live_client, BOT)
    rig.handle(
        [event_message(approval_event(suspension.id, "g1"))], ScriptedAgent([_final("done")])
    )
    again = rig.handle(
        [event_message(approval_event(suspension.id, "g1", event_id="ap-2"))], ScriptedAgent([])
    )
    assert again.settled == {"ap-2": "complete"}
    assert len(server.comments[42]) == 1 and len(server.calls("POST", "comments")) == 1


def test_assignees_approved_by_the_leader_are_added_once():
    rig, server = live_rig()
    server.assignable |= {"hana", "ken"}
    suspension = rig.suspend(assignees("g2"))
    rig.github = LiveGitHubWriter(rig.live_client, BOT)
    rig.handle(
        [event_message(approval_event(suspension.id, "g2", actor=LEADER))],
        ScriptedAgent([_final("done")]),
    )
    assert server.assignees[42] == ["hana", "ken"]
    out = rig.only_suspension().call("g2").output or ""
    assert "now: hana, ken" in out


# ---- worker の組み立て ----


def test_without_the_app_settings_live_is_not_ready_and_sim_projects_still_work(
    monkeypatch, tmp_path
):
    monkeypatch.delenv("AZURE_APPS_KEY_VAULT_ENDPOINT", raising=False)
    assert worker.build_live_github(tmp_path, object()) is None  # type: ignore[arg-type]


def test_the_repo_config_has_both_app_ids_so_the_worker_can_build_live(monkeypatch):
    monkeypatch.setenv("AZURE_APPS_KEY_VAULT_ENDPOINT", "https://kva-test.vault.azure.net/")
    live = worker.build_live_github(REPO_ROOT / "config", object())  # type: ignore[arg-type]
    assert live is not None  # 鍵は呼ぶときに読むので、ここでは Key Vault に触れない


def test_the_crash_fault_is_off_by_default_and_rejects_unknown_names():
    assert worker._faults_from_env(None) is None
    assert worker._faults_from_env("") is None
    assert callable(worker._faults_from_env("crash_after_github_comment"))
    with pytest.raises(ValueError, match="読めない"):
        worker._faults_from_env("crash_everything")


def test_run_batch_hands_the_reader_to_the_tools():
    """worker が持つ読み手が、run のツールに渡る（sim のプロジェクトは入口で断られる）。"""
    api = Api()
    agent = ScriptedAgent(
        [
            NeedsTools(
                (ToolCall("c1", "github_list_pulls", json.dumps({"repo": LIVE_REPO})),), "s", "r1"
            ),
            Final("done", "s", "r2"),
        ]
    )
    result = run_batch(
        [make_event("e1")],
        InMemoryStore(),
        agent,
        timers=make_timer_harness().service,
        chat=FakeChat(),
        policy=real_policy(),
        github=LIVE,
        github_reader=GitHubReader(api),
    )
    assert api.calls == ["/pulls"] and result.tool_names == ("github_list_pulls",)
    assert result.round_trips == 1

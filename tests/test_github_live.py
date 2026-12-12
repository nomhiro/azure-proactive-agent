"""本物の GitHub への書き込み（M7 の単位 A2、設計書 12.4、20章）。

GitHub の書き込みに冪等キーはない。実行したあと commit の前に落ちて、同じ承認がもう一度来ても、
コメントは1件のまま。印（call_id）の文字列に加えて、作者が書き込み用 App のボットであることも条件。
"""

import httpx
import pytest

from fakes_github import BOT, REPO, GitHubServer, make_pem
from proactive_agent.github_client import GitHubApiError, GitHubClient, InstallationTokens
from proactive_agent.github_live import LiveGitHubWriter, marker_for

PEM = make_pem()


def build(server: GitHubServer | None = None, after=None) -> tuple[LiveGitHubWriter, GitHubServer]:
    server = server or GitHubServer()
    http = httpx.Client(transport=httpx.MockTransport(server))
    client = GitHubClient(http, InstallationTokens(http, 1, lambda: PEM, clock=server.clock))
    return LiveGitHubWriter(client, BOT, after_comment_created=after), server


def comment(call_id: str, body: str = "レビューをお願いします", number: int = 3) -> tuple:
    return call_id, "github_comment", {"repo": REPO, "number": number, "body": body}


def assign(call_id: str, assignees: list[str], number: int = 3) -> tuple:
    return (
        call_id,
        "github_set_assignees",
        {"repo": REPO, "number": number, "assignees": assignees},
    )


# ---- コメント ----


def test_a_comment_is_posted_once_with_a_hidden_marker_and_the_marker_is_not_in_the_card_text():
    writer, server = build()
    out = writer.execute(*comment("call-1"))
    (posted,) = server.comments[3]
    assert posted["body"] == f"レビューをお願いします\n\n{marker_for('call-1')}"
    assert out == f"Done. The comment was posted to {REPO}#3 ({posted['html_url']})."


def test_the_same_approval_run_again_does_not_post_a_second_comment_and_returns_the_same_output():
    writer, server = build()
    first = writer.execute(*comment("call-1"))
    again = writer.execute(*comment("call-1"))
    assert again == first
    assert len(server.comments[3]) == 1 and len(server.calls("POST", "comments")) == 1


def test_a_crash_after_the_post_is_recovered_by_the_marker_on_the_retry():
    """実行のあと、commit の前に落ちる窓。1回目は作った直後に落ち、2回目は印を見つけて作らない。"""

    class Crash(Exception):
        pass

    def crash() -> None:
        raise Crash

    writer, server = build(after=crash)
    with pytest.raises(Crash):
        writer.execute(*comment("call-1"))
    assert len(server.comments[3]) == 1
    out = writer.execute(*comment("call-1"))  # 再配信。落とす経路を通らない
    assert len(server.comments[3]) == 1
    assert server.comments[3][0]["html_url"] in out


def test_the_crash_hook_runs_only_when_a_comment_was_just_created():
    calls: list[int] = []
    writer, _ = build(after=lambda: calls.append(1))
    writer.execute(*comment("call-1"))
    writer.execute(*comment("call-1"))
    assert calls == [1]


def test_another_approval_for_the_same_issue_is_a_new_comment():
    writer, server = build()
    writer.execute(*comment("call-1", "一つめ"))
    writer.execute(*comment("call-2", "二つめ"))
    assert [c["body"].split("\n")[0] for c in server.comments[3]] == ["一つめ", "二つめ"]


def test_a_marker_written_by_someone_else_does_not_stop_the_real_comment():
    """印は公開の Issue に誰でも書ける。ボットの作者でなければ、実行を止める材料にしない。"""
    writer, server = build()
    server.seed_comment(3, f"偽物 {marker_for('call-1')}", "mallory")
    server.seed_comment(3, f"人の Bot {marker_for('call-1')}", "other-app[bot]", "Bot")
    writer.execute(*comment("call-1"))
    assert len(server.comments[3]) == 3
    assert server.comments[3][-1]["user"]["login"] == BOT


def test_the_marker_is_found_past_the_first_page_of_comments():
    writer, server = build()
    for i in range(120):
        server.seed_comment(3, f"雑談 {i}", "someone")
    server.seed_comment(3, f"済み {marker_for('call-1')}", BOT, "Bot")
    out = writer.execute(*comment("call-1"))
    assert len(server.comments[3]) == 121 and "#issuecomment-" in out
    assert len(server.calls("POST", "comments")) == 0


def test_a_missing_issue_is_reported_as_a_failure_text_and_changes_nothing():
    writer, server = build()
    server.failures[("GET", "comments")] = [404]
    out = writer.execute(*comment("call-1"))
    assert out.startswith("Failed:") and "HTTP 404" in out and f"{REPO}#3" in out
    assert server.comments == {}


@pytest.mark.parametrize("status", [500, 502, 403, 429])
def test_a_temporary_failure_raises_so_the_approval_is_redelivered(status: int):
    writer, server = build()
    server.failures[("POST", "comments")] = [status]
    with pytest.raises(GitHubApiError):
        writer.execute(*comment("call-1"))
    assert server.comments == {}
    writer.execute(*comment("call-1"))  # 次の配信で通る
    assert len(server.comments[3]) == 1


# ---- 担当者 ----


def test_assignees_are_added_not_replaced_and_adding_again_changes_nothing():
    writer, server = build()
    server.assignees[3] = ["alice"]
    server.assignable |= {"alice"}
    first = writer.execute(*assign("c1", ["nomhiro"]))
    again = writer.execute(*assign("c1", ["nomhiro"]))
    assert server.assignees[3] == ["alice", "nomhiro"]
    assert first == again == f"Done. The assignees of {REPO}#3 are now: alice, nomhiro."


def test_a_login_that_github_ignores_is_reported_not_called_done():
    writer, _ = build()
    out = writer.execute(*assign("c1", ["nomhiro", "stranger"]))
    assert "now: nomhiro." in out and "did not assign stranger" in out


def test_nobody_assigned_is_not_reported_as_success():
    writer, _ = build()
    out = writer.execute(*assign("c1", ["stranger"]))
    assert "now: (none)" in out and "did not assign stranger" in out


def test_an_unknown_tool_is_an_error():
    writer, _ = build()
    with pytest.raises(ValueError, match="知らない"):
        writer.execute("c1", "github_delete_repo", {"repo": REPO, "number": 1})

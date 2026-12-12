"""installation token と REST の呼び出し（M7 の単位 A2、設計書 20章）。

見るのは外から見えること。token はキャッシュされて期限の前に取り直される、repo だけに絞られる、
失効したら 1 回だけ取り直す、ログの署名つき URL に認証の鍵を送らない、秘密は例外に出ない。
"""

from datetime import timedelta

import httpx
import pytest

from fakes_github import REPO, SIGNED_LOG_URL, Clock, GitHubServer, make_pem
from proactive_agent.github_client import (
    TOKEN_MARGIN_SECONDS,
    GitHubApiError,
    GitHubClient,
    InstallationTokens,
)

PEM = make_pem()


def build(server: GitHubServer | None = None) -> tuple[GitHubClient, GitHubServer, Clock]:
    server = server or GitHubServer()
    http = httpx.Client(transport=httpx.MockTransport(server))
    tokens = InstallationTokens(http, 123, lambda: PEM, clock=server.clock)
    return GitHubClient(http, tokens), server, server.clock


def test_a_token_is_scoped_to_one_repo_and_reused_until_just_before_it_expires():
    client, server, clock = build()
    client.get(REPO, "/issues/1/comments")
    client.get(REPO, "/issues/2/comments")
    assert server.token_count == 1
    assert server.token_bodies == [{"repositories": ["proactive-agent-demo"]}]
    clock.now += (server.token_lifetime - timedelta(seconds=TOKEN_MARGIN_SECONDS + 5)).seconds
    client.get(REPO, "/issues/1/comments")
    assert server.token_count == 1
    clock.now += 10
    client.get(REPO, "/issues/1/comments")
    assert server.token_count == 2
    assert len(server.calls("GET", "/installation")) == 1  # installation の ID は覚える


def test_app_calls_use_a_jwt_and_repo_calls_use_the_installation_token():
    client, server, _ = build()
    client.get(REPO, "/issues/1/comments")
    first, second, third = server.requests
    assert first.headers["authorization"].startswith("Bearer eyJ")  # JWT
    assert second.headers["authorization"].startswith("Bearer eyJ")
    assert third.headers["authorization"] == "Bearer ghs_TOKEN1"
    assert third.headers["x-github-api-version"] == "2022-11-28"


def test_a_revoked_token_is_replaced_once_and_the_call_goes_through():
    client, server, _ = build()
    client.get(REPO, "/issues/1/comments")
    server.revoked.add("ghs_TOKEN1")
    assert client.get(REPO, "/issues/1/comments") == []
    assert server.token_count == 2


def test_a_second_401_is_an_error_not_a_loop():
    client, server, _ = build()
    server.failures[("GET", "comments")] = [401, 401]
    with pytest.raises(GitHubApiError) as e:
        client.get(REPO, "/issues/1/comments")
    assert e.value.status == 401 and server.token_count == 2


def test_errors_carry_the_status_and_githubs_message_but_never_a_token_or_url():
    client, server, _ = build()
    server.failures[("GET", "comments")] = [422]
    with pytest.raises(GitHubApiError) as e:
        client.get(REPO, "/issues/1/comments")
    text = f"{e.value} {e.value!r}"
    assert e.value.is_bad_request and "injected 422" in text
    assert "ghs_" not in text and "api.github.com" not in text


@pytest.mark.parametrize(("status", "bad"), [(404, True), (410, True), (422, True), (403, False)])
def test_only_missing_or_invalid_requests_count_as_bad_requests(status: int, bad: bool):
    assert GitHubApiError(status, "x").is_bad_request is bad


def test_pages_are_read_to_the_end_and_a_runaway_list_fails_instead_of_being_cut():
    client, server, _ = build()
    for i in range(250):
        server.seed_comment(7, f"c{i}", "someone")
    assert len(client.get_all_pages(REPO, "/issues/7/comments", {}, max_pages=3)) == 250
    with pytest.raises(GitHubApiError, match="読めない"):
        client.get_all_pages(REPO, "/issues/7/comments", {}, max_pages=2)


def test_the_job_log_follows_the_signed_url_without_sending_the_token():
    client, server, _ = build()
    server.log_text = "step failed"
    assert client.job_log(REPO, 9) == "step failed"
    log_request = server.requests[-1]
    assert str(log_request.url) == SIGNED_LOG_URL
    assert "authorization" not in log_request.headers


def test_a_failed_log_download_does_not_leak_the_signed_url():
    server = GitHubServer()

    def transport(request: httpx.Request) -> httpx.Response:
        if request.url.host == "logs.example.test":
            raise httpx.ConnectError(f"boom {request.url}", request=request)
        return server(request)

    http = httpx.Client(transport=httpx.MockTransport(transport))
    client = GitHubClient(http, InstallationTokens(http, 1, lambda: PEM, clock=server.clock))
    with pytest.raises(GitHubApiError) as e:
        client.job_log(REPO, 9)
    assert "SIGNED-SECRET" not in f"{e.value} {e.value!r} {e.value.__cause__!r}"

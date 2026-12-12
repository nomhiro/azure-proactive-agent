"""本物の GitHub への書き込み（設計書 12.4、20章）。承認のあとに worker が実行する（GitHubWriter）。

書き込み用の App（Issues と Pull requests の write だけ）の token を使う。

GitHub のコメントの作成に冪等キーはない。実行したあと、結果を commit する前に落ちると、同じ承認の
実行がもう一度来る。それでコメントが2つにならないよう、本文の末尾に隠しの印
`<!-- proactive-agent:call_id=<call_id> -->` を入れ、実行の前に、その Issue か PR の全コメントから
「印が本文にあり、作者が書き込み用 App のボット」のものを探す。
あれば作らず、そのコメントを結果にする。
作者を条件にするのは、ほかの人が印を書き込んでも、実行を止められないようにするため。

担当者の追加は、すでにいる人を置き換えない集合への追加なので、やり直しても同じ結果になる。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, Protocol

from proactive_agent.github_client import GitHubApiError

log = logging.getLogger(__name__)

MARKER_PREFIX = "<!-- proactive-agent:call_id="
MAX_COMMENT_PAGES = 30  # 3000 件まで。超えたら、印がないと言い切れないので失敗にする


class WriteApi(Protocol):
    def get_all_pages(
        self, repo: str, path: str, params: dict[str, Any], *, max_pages: int
    ) -> list[Any]: ...

    def post(self, repo: str, path: str, body: dict[str, Any]) -> Any: ...


def marker_for(call_id: str) -> str:
    return f"{MARKER_PREFIX}{call_id} -->"


def bot_login_of(slug: str) -> str:
    """GitHub App が書いたコメントの作者のログイン。"""
    return f"{slug}[bot]"


class LiveGitHubWriter:
    """承認された書き込みを、本物の GitHub に1回だけ反映する。

    after_comment_created は、コメントを新しく作った直後にだけ呼ぶ。障害の注入に使う
    （commit の前に落ちる）。印が見つかった経路では呼ばない。やり直しでは、もう落ちない。
    """

    def __init__(
        self,
        api: WriteApi,
        bot_login: str,
        after_comment_created: Callable[[], None] | None = None,
    ) -> None:
        self._api = api
        self._bot = bot_login.lower()
        self._after_comment_created = after_comment_created

    def execute(self, call_id: str, tool: str, arguments: dict[str, Any]) -> str:
        repo, number = str(arguments["repo"]), int(arguments["number"])
        try:
            if tool == "github_comment":
                return self._comment(call_id, repo, number, str(arguments["body"]))
            if tool == "github_set_assignees":
                return self._assign(repo, number, [str(a) for a in arguments["assignees"]])
        except GitHubApiError as e:
            if not e.is_bad_request:
                raise  # 一時的な失敗や権限の問題。承認のイベントを再配信して、やり直す
            log.warning("GitHub が断った call=%s tool=%s HTTP %d", call_id, tool, e.status)
            return (
                f"Failed: GitHub refused the request (HTTP {e.status}: {e.message}). "
                f"Nothing was changed on {repo}#{number}."
            )
        raise ValueError(f"知らない書き込み: {tool}")

    def _comment(self, call_id: str, repo: str, number: int, body: str) -> str:
        found = self._existing_comment(call_id, repo, number)
        if found is not None:
            log.info(
                "コメントは作成済み（印あり）。作らずに結果にする call=%s repo=%s", call_id, repo
            )
            return _comment_done(repo, number, found["html_url"])
        created = self._api.post(
            repo,
            f"/issues/{number}/comments",
            {"body": f"{body}\n\n{marker_for(call_id)}"},
        )
        log.info("コメントを作った call=%s repo=%s#%d", call_id, repo, number)
        if self._after_comment_created is not None:
            self._after_comment_created()
        return _comment_done(repo, number, created["html_url"])

    def _existing_comment(self, call_id: str, repo: str, number: int) -> dict[str, Any] | None:
        marker = marker_for(call_id)
        comments = self._api.get_all_pages(
            repo, f"/issues/{number}/comments", {}, max_pages=MAX_COMMENT_PAGES
        )
        return next(
            (
                c
                for c in comments
                if marker in (c.get("body") or "")
                and str((c.get("user") or {}).get("login", "")).lower() == self._bot
            ),
            None,
        )

    def _assign(self, repo: str, number: int, assignees: list[str]) -> str:
        issue = self._api.post(repo, f"/issues/{number}/assignees", {"assignees": assignees})
        now = sorted(str(a["login"]) for a in issue.get("assignees") or [])
        # 担当者にできない人は、GitHub が黙って無視する。付かなかったことを結果に書く
        applied = {login.lower() for login in now}
        ignored = [a for a in assignees if a.lower() not in applied]
        target = f"{repo}#{number}"
        text = f"Done. The assignees of {target} are now: {', '.join(now) or '(none)'}."
        if ignored:
            text += f" GitHub did not assign {', '.join(ignored)} (they cannot be assigned)."
        return text


def _comment_done(repo: str, number: int, url: str) -> str:
    return f"Done. The comment was posted to {repo}#{number} ({url})."

"""GitHub の実行先をプロジェクトごとに決める（設計書 20章）。

担当割り当て（config/assignments.yaml）の `github: sim | live` が、そのプロジェクトの
GitHub への呼び出しの実行先を決める。承認後の書き込みも読み取りのツールも、この値だけを見る。
worker 全体の設定にはしない。`contoso/*` のような架空の repo を、同じ名前の他人の公開 repo として
読んだり書いたりしないためである。

- sim の担当（checkout-demo、verify-*）は、GitHub を呼ばない。書き込みは模擬に記録する。
- live の担当は、読み取りも書き込みも、そのプロジェクトの担当 repo にだけ向く。
- 実行先が決まらない repo（担当割り当てにない）は、どちらにも流さずに例外にする。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from proactive_agent.approvals import GitHubWriter
from proactive_agent.rules import Assignment, GitHubTarget

# 本文の @メンション。直前が単語の文字（メールアドレス）のときだけ除く。ほかは、通知が届くか
# 分からないので、メンションとして検査する（閉じる側に倒す）。
# チーム（@org/team）は org / team を含む文字列全体を1つのメンションとして扱う。
_MENTION = re.compile(r"(?<!\w)@([A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:/[A-Za-z0-9_.\-]+)?)")


class GitHubNotConfigured(Exception):
    """live の担当なのに、本物の GitHub への書き込みの設定がない。"""


class GitHubTargetError(Exception):
    """担当割り当てにない repo への呼び出し。どちらの実行先にも流さない。"""


@dataclass(frozen=True)
class GitHubScope:
    """1つのプロジェクトの GitHub への呼び出しの範囲。ツールが見られるのは、これだけ。"""

    repos: frozenset[str] = frozenset()
    target: GitHubTarget = "sim"
    # 担当者にできる、@メンションしてよい GitHub のログイン（小文字）。None は制限なし（sim だけ）
    allowed_logins: frozenset[str] | None = None
    # live の書き込みの設定が worker にあるか。ないのに live のツールを呼ばせない
    live_ready: bool = False

    def refusal_for_write(self) -> str | None:
        if self.target == "live" and not self.live_ready:
            return "このプロジェクトの GitHub は live だが、書き込みの設定がない。人に知らせる"
        return None

    def refusal_for_read(self) -> str | None:
        """読み取りのツールが、GitHub を呼ぶ前に必ず通る。sim は GitHub を呼ばない。"""
        if self.target != "live":
            return (
                "このプロジェクトの GitHub は模擬（sim）なので、読み取りはできない。"
                "GitHub のツールを、このプロジェクトでは繰り返し呼ばない"
            )
        if not self.live_ready:
            return "このプロジェクトの GitHub は live だが、読み取りの設定がない。人に知らせる"
        return None

    def login_problem(self, logins: Sequence[str]) -> str | None:
        """許可されていないログインがあれば、その理由。allowed_logins がなければ検査しない。"""
        if self.allowed_logins is None:
            return None
        outside = sorted({login for login in logins if login.lower() not in self.allowed_logins})
        if not outside:
            return None
        allowed = ", ".join(sorted(self.allowed_logins)) or "（なし）"
        return (
            f"このプロジェクトで許可されていないログイン: {', '.join(outside)}。"
            f"許可されているのは {allowed} だけ"
        )


NO_GITHUB = GitHubScope()


def mentions_in(text: str) -> list[str]:
    return _MENTION.findall(text)


def scopes_by_project(
    assignments: Sequence[Assignment], *, live_ready: bool = False
) -> dict[str, GitHubScope]:
    """プロジェクトごとの GitHub の範囲。担当割り当てが矛盾していたら例外にする。"""
    found: dict[str, list[Assignment]] = {}
    for a in assignments:
        if a.source == "github":
            found.setdefault(a.project_id, []).append(a)
    target_of: dict[str, tuple[str, GitHubTarget]] = {}
    scopes: dict[str, GitHubScope] = {}
    for project, group in found.items():
        targets = {a.github for a in group}
        if len(targets) != 1:
            raise ValueError(f"{project}: 担当割り当ての github が揃っていない: {sorted(targets)}")
        repos = frozenset(r for a in group for r in a.repos)
        target = targets.pop()
        for repo in repos:
            other, other_target = target_of.setdefault(repo.lower(), (project, target))
            if other_target != target:
                raise ValueError(
                    f"{repo} が実行先の違う2つのプロジェクト（{other}、{project}）の担当"
                )
        logins = frozenset(login.lower() for a in group for login in a.allowed_logins)
        scopes[project] = GitHubScope(
            repos, target, logins if target == "live" else None, live_ready
        )
    return scopes


class RoutingGitHubWriter:
    """承認後の書き込みを、repo の担当割り当てに従って sim か live に流す（GitHubWriter）。"""

    def __init__(
        self,
        scopes: Mapping[str, GitHubScope],
        sim: GitHubWriter,
        live: GitHubWriter | None = None,
    ) -> None:
        self._target_of = {
            repo.lower(): scope.target for scope in scopes.values() for repo in scope.repos
        }
        self._sim = sim
        self._live = live

    def execute(self, call_id: str, tool: str, arguments: dict[str, Any]) -> str:
        repo = str(arguments["repo"])
        target = self._target_of.get(repo.lower())
        if target == "sim":
            return self._sim.execute(call_id, tool, arguments)
        if target == "live":
            if self._live is None:
                raise GitHubNotConfigured(f"{repo}: live の書き込みの設定がない")
            return self._live.execute(call_id, tool, arguments)
        raise GitHubTargetError(f"{repo} は担当割り当てにない。どちらにも書かない")

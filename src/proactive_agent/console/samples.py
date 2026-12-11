"""運用コンソールが送る、GitHub の webhook と同じ形のイベントの雛形（設計書 11章、12.3）。

実際の webhook の payload のうち、Triage のルールと要約が読む項目だけを持つ。
項目のパスは GitHub のドキュメント（REST のスキーマ）に基づく。docs/design.md の 15.7 を見る。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

DEFAULT_REPO = "contoso/checkout-api"


def _repository(repo: str) -> dict[str, Any]:
    return {"full_name": repo, "default_branch": "main"}


def _human(login: str = "example-tanaka") -> dict[str, Any]:
    return {"login": login, "type": "User"}


def _ci_failed_on_main(repo: str) -> dict[str, Any]:
    return {
        "action": "completed",
        "workflow_run": {
            "name": "build-and-test",
            "conclusion": "failure",
            "head_branch": "main",
            "head_sha": "9f1c2d3e4b5a69788796a5b4c3d2e1f001122334",
        },
        "repository": _repository(repo),
        "sender": _human("example-sato"),
    }


def _p0_issue(repo: str) -> dict[str, Any]:
    return {
        "action": "opened",
        "issue": {
            "number": 31,
            "title": "決済が二重に請求される",
            "body": "同じ注文で決済 API が2回呼ばれ、二重に請求された。顧客から連絡がある。",
            "labels": [{"name": "P0"}, {"name": "bug"}],
            "assignees": [],
        },
        "repository": _repository(repo),
        "sender": _human("example-suzuki"),
    }


def _pr_opened(repo: str) -> dict[str, Any]:
    return {
        "action": "opened",
        "pull_request": {
            "number": 44,
            "title": "クーポン入力の検証を追加する",
            "body": "空のクーポンで 500 を返す問題を直す。",
            "labels": [],
            "merged": False,
        },
        "repository": _repository(repo),
        "sender": _human("example-tanaka"),
    }


def _push(repo: str) -> dict[str, Any]:
    return {
        "ref": "refs/heads/main",
        "before": "0" * 40,
        "after": "1" * 40,
        "commits": [],
        "repository": _repository(repo),
        "sender": _human("example-tanaka"),
    }


def _bot_issue(repo: str) -> dict[str, Any]:
    return {
        "action": "opened",
        "issue": {
            "number": 52,
            "title": "Dependency Dashboard",
            "body": "自動で作られた依存関係の一覧。",
            "labels": [],
            "assignees": [],
        },
        "repository": _repository(repo),
        "sender": {"login": "renovate[bot]", "type": "Bot"},
    }


def _issue_comment_blocked(repo: str) -> dict[str, Any]:
    return {
        "action": "created",
        "issue": {"number": 27, "title": "決済 API の移行", "labels": [], "assignees": []},
        "comment": {
            "body": "レビューを待っているが2日たっても誰も見ていない。作業が止まっている。"
        },
        "repository": _repository(repo),
        "sender": _human("example-tanaka"),
    }


def _dependabot_critical(repo: str) -> dict[str, Any]:
    return {
        "action": "created",
        "alert": {
            "number": 9,
            "security_advisory": {
                "severity": "critical",
                "summary": "lodash のプロトタイプ汚染による任意コード実行",
            },
        },
        "repository": _repository(repo),
        # 送り主がボットでも、組織の必須ルールが先に当たって起こす。
        "sender": {"login": "dependabot[bot]", "type": "Bot"},
    }


def _untriaged_bug(repo: str) -> dict[str, Any]:
    return {
        "action": "opened",
        "issue": {
            "number": 58,
            "title": "クーポンが空だと注文確認画面で 500 になる",
            "body": "クーポン欄を空のまま注文確認へ進むと 500 が返る。担当者はまだいない。",
            "labels": [],
            "assignees": [],
        },
        "repository": _repository(repo),
        "sender": _human("example-suzuki"),
    }


@dataclass(frozen=True)
class Sample:
    key: str
    title: str
    event_name: str  # X-GitHub-Event
    expected: str  # 画面に出す、期待する判断のしかた
    build: Callable[[str], dict[str, Any]]
    repo: str = DEFAULT_REPO


SAMPLES: tuple[Sample, ...] = (
    Sample("ci-failed", "main の CI が失敗", "workflow_run", "ルール: wake", _ci_failed_on_main),
    Sample("p0-issue", "P0 の Issue", "issues", "ルール: wake", _p0_issue),
    Sample(
        "dependabot-critical",
        "dependabot critical",
        "dependabot_alert",
        "組織のルール: wake",
        _dependabot_critical,
    ),
    Sample("pr-opened", "PR の作成", "pull_request", "ルール: record", _pr_opened),
    Sample("push", "push", "push", "ルール: ignore", _push),
    Sample("bot-issue", "ボットの Issue", "issues", "ルール: ignore", _bot_issue),
    Sample("untriaged-bug", "ラベルなしの不具合 Issue", "issues", "モデルが判断", _untriaged_bug),
    Sample(
        "issue-comment",
        "作業が止まっているコメント",
        "issue_comment",
        "モデルが判断",
        _issue_comment_blocked,
    ),
    Sample(
        "other-repo",
        "担当のないリポジトリの PR",
        "pull_request",
        "ルーティング: ignore",
        _pr_opened,
        repo="contoso/unrelated",
    ),
)

BY_KEY = {s.key: s for s in SAMPLES}

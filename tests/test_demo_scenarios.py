"""デモ用リポジトリでシナリオを起こす script（M7 の単位 B、設計書 20.13 から）。

GitHub と Azure は呼ばない。次を確かめる。
- seed と ci-fail の変更が、デモ用リポジトリのテストを意図どおりに通す・落とす（実際に動かす）
- コミットの作者が noreply アドレスで、gh のログインが持ち主でなければ止まる
- ボットは持ち主だけをレビュアーに頼み、すでに頼んであれば頼み直さない
- Dependabot は、critical の助言がなければ何も変えず、security update を有効にしない
"""

import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from fakes import REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import demo_scenarios as ds  # noqa: E402

DEMO_REPO = REPO_ROOT / "demo" / "github-repo"


def pytest_in(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
        cwd=root,
        env={**os.environ, "PYTHONPATH": "src"},
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


@pytest.fixture
def demo_copy(tmp_path: Path) -> Path:
    target = tmp_path / "demo"
    shutil.copytree(DEMO_REPO, target)
    return target


# ---- 変更の中身 --------------------


def test_the_seeded_merged_pr_keeps_the_demo_tests_green(demo_copy: Path):
    """マージ済みの PR で main が赤くなると、朝の brief の材料が変わってしまう。"""
    ds.write_files(ds.SEED_FILES[ds.MERGED_BRANCH])(demo_copy)
    done = pytest_in(demo_copy)
    assert done.returncode == 0, done.stdout
    assert (demo_copy / "tests" / "test_receipt.py").exists()


def test_ci_fail_breaks_exactly_the_discount_rounding_test(demo_copy: Path):
    assert pytest_in(demo_copy).returncode == 0
    ds.break_pricing(demo_copy)
    done = pytest_in(demo_copy)
    assert done.returncode == 1
    assert "test_discount_rounds_down" in done.stdout
    assert "1 failed" in done.stdout


def test_ci_fail_refuses_when_the_demo_repo_no_longer_has_the_expected_line(demo_copy: Path):
    path = demo_copy / ds.PRICING
    path.write_text("def apply_discount(price, percent):\n    return price\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        ds.break_pricing(demo_copy)


def test_the_stale_review_pr_changes_only_a_document():
    assert list(ds.SEED_FILES[ds.STALE_BRANCH]) == ["docs/usage.md"]


# ---- 時間 --------------------


@pytest.mark.parametrize(
    ("utc", "expected"),
    [
        (datetime(2026, 12, 14, 0, 0, tzinfo=UTC), True),  # 月曜 9:00 JST
        (datetime(2026, 12, 14, 9, 59, tzinfo=UTC), True),  # 月曜 18:59 JST
        (datetime(2026, 12, 14, 10, 0, tzinfo=UTC), False),  # 月曜 19:00 JST
        (datetime(2026, 12, 13, 23, 59, tzinfo=UTC), False),  # 月曜 8:59 JST
        (datetime(2026, 12, 12, 21, 0, tzinfo=UTC), False),  # 日曜 6:00 JST
        (datetime(2026, 12, 12, 3, 0, tzinfo=UTC), False),  # 土曜 12:00 JST
    ],
)
def test_contact_hours_follow_the_charter(utc: datetime, expected: bool):
    assert ds.in_contact_hours(utc) is expected


# ---- アカウントとコミットの作者 --------------------


def test_the_script_stops_when_gh_is_logged_in_as_someone_else(monkeypatch):
    monkeypatch.setattr(ds, "run", lambda *cmd, **kw: "someone-else")
    with pytest.raises(SystemExit, match="someone-else"):
        ds.ensure_owner_account()


def test_commits_are_authored_with_the_noreply_address_only(tmp_path: Path, monkeypatch):
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(ds, "run", lambda *cmd, **kw: calls.append(cmd) or "")
    ds.Clone(tmp_path / "c", "nomhiro", "68546041")
    configured = [c for c in calls if c[:2] == ("git", "config")]
    assert (
        "git",
        "config",
        "user.email",
        "68546041+nomhiro@users.noreply.github.com",
    ) in configured
    assert not any("@gmail" in part for c in calls for part in c)


# ---- ボットがレビュアーを頼む --------------------


class FakeBot:
    """書き込み用 App のクライアントの偽物。呼ばれた POST を記録する。"""

    def __init__(self, requested: list[str]) -> None:
        self.requested = requested
        self.posts: list[tuple[str, dict[str, Any]]] = []

    def get(self, repo: str, path: str, params: dict | None = None) -> Any:
        assert path == "/pulls/9"
        return {"requested_reviewers": [{"login": login} for login in self.requested]}

    def post(self, repo: str, path: str, body: dict[str, Any]) -> Any:
        assert repo == ds.REPO
        self.posts.append((path, body))
        return {"number": 9}


class FakeClone:
    def commit_branch(self, *args: Any) -> None:
        raise AssertionError("ブランチはすでにある")


def stale_pr_exists(monkeypatch) -> None:
    monkeypatch.setattr(ds, "remote_branch_exists", lambda clone, branch: True)
    monkeypatch.setattr(ds, "find_pull", lambda branch: {"number": 9})


def test_the_bot_requests_only_the_owner_as_reviewer(monkeypatch):
    stale_pr_exists(monkeypatch)
    bot = FakeBot(requested=[])
    assert ds.seed_stale_review(FakeClone(), bot) == 9
    assert bot.posts == [("/pulls/9/requested_reviewers", {"reviewers": ["nomhiro"]})]


def test_the_bot_does_not_request_again_when_the_owner_is_already_waiting(monkeypatch):
    stale_pr_exists(monkeypatch)
    bot = FakeBot(requested=["nomhiro"])
    ds.seed_stale_review(FakeClone(), bot)
    assert bot.posts == []


def test_the_bot_opens_the_pr_when_only_the_branch_exists(monkeypatch):
    monkeypatch.setattr(ds, "remote_branch_exists", lambda clone, branch: True)
    monkeypatch.setattr(ds, "find_pull", lambda branch: None)
    bot = FakeBot(requested=[])
    ds.seed_stale_review(FakeClone(), bot)
    created = [body for path, body in bot.posts if path == "/pulls"]
    assert len(created) == 1
    assert created[0]["head"] == ds.STALE_BRANCH
    assert created[0]["base"] == "main"


# ---- seed の冪等 --------------------


def test_a_merged_seed_pr_is_not_created_or_merged_again(monkeypatch):
    monkeypatch.setattr(ds, "find_pull", lambda branch: {"number": 3, "merged_at": "2026-12-12"})
    monkeypatch.setattr(ds, "merge_pull", lambda n: pytest.fail("マージし直した"))
    monkeypatch.setattr(ds, "open_pull_as_owner", lambda *a: pytest.fail("PR を作り直した"))
    assert ds.pr_flow(FakeClone(), "b", "t", "body", "m", lambda root: None) == 3


def test_an_open_seed_pr_is_merged_without_a_second_commit(monkeypatch):
    monkeypatch.setattr(ds, "find_pull", lambda branch: {"number": 3, "merged_at": None})
    merged: list[int] = []
    monkeypatch.setattr(ds, "merge_pull", merged.append)
    assert ds.pr_flow(FakeClone(), "b", "t", "body", "m", lambda root: None) == 3
    assert merged == [3]


# ---- Dependabot --------------------


class FakeGitHub:
    """gh の呼び出しの記録と、決めた応答。"""

    def __init__(
        self,
        advisories: list[dict[str, Any]],
        security_updates: bool = False,
        alerts_status: int = 404,
    ) -> None:
        self.advisories = advisories
        self.security_updates = security_updates
        self.alerts_status = alerts_status
        self.calls: list[tuple[str, str]] = []

    def api(self, method: str, path: str, body: dict | None = None) -> Any:
        self.calls.append((method, path))
        if path.startswith("advisories"):
            return self.advisories
        if path.endswith("/automated-security-fixes"):
            return {"enabled": self.security_updates}
        raise AssertionError(f"想定外の呼び出し {method} {path}")

    def status(self, method: str, path: str, body: dict | None = None) -> tuple[int, str]:
        self.calls.append((method, path))
        if method == "GET":
            return self.alerts_status, ""
        return 204, ""


def advisory(patched: str | None = "2026.10.18") -> dict[str, Any]:
    return {
        "ghsa_id": "GHSA-6q48-6c7w-9gw2",
        "cve_id": "CVE-2026-144304",
        "severity": "critical",
        "vulnerabilities": [{"package": {"name": "certifi"}, "first_patched_version": patched}],
    }


def dependabot_args(**overrides: Any):
    import argparse

    return argparse.Namespace(package="certifi", version="2026.9.1", remove=False, **overrides)


def wire(monkeypatch, github: FakeGitHub) -> None:
    monkeypatch.setattr(ds, "ensure_owner_account", lambda: "1")
    monkeypatch.setattr(ds, "gh_api", github.api)
    monkeypatch.setattr(ds, "gh_status", github.status)
    monkeypatch.setattr(ds, "warm_ingest", lambda: None)
    monkeypatch.setattr(ds, "warn_if_outside_contact_hours", lambda: None)

    class NoClone:
        def __enter__(self):
            raise AssertionError("警告の前提が整わないのに、クローンまで進んだ")

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(ds, "clone_for", lambda user_id: NoClone())


def test_dependabot_changes_nothing_when_no_critical_advisory_matches(monkeypatch):
    github = FakeGitHub(advisories=[])
    wire(monkeypatch, github)
    with pytest.raises(SystemExit, match="critical の助言がない"):
        ds.cmd_dependabot(dependabot_args())
    assert all(method == "GET" for method, _ in github.calls)


def test_dependabot_asks_the_advisory_db_for_the_exact_version(monkeypatch):
    github = FakeGitHub(advisories=[])
    wire(monkeypatch, github)
    with pytest.raises(SystemExit):
        ds.cmd_dependabot(dependabot_args())
    (method, path), *_ = github.calls
    assert method == "GET"
    assert "affects=certifi@2026.9.1" in path
    assert "severity=critical" in path
    assert "type=reviewed" in path


def test_dependabot_stops_when_security_updates_are_already_on(monkeypatch):
    github = FakeGitHub(advisories=[advisory()], security_updates=True)
    wire(monkeypatch, github)
    with pytest.raises(SystemExit, match="automated-security-fixes"):
        ds.cmd_dependabot(dependabot_args())
    assert not any(method != "GET" for method, _ in github.calls)


def test_dependabot_enables_alerts_but_never_touches_security_updates(monkeypatch):
    github = FakeGitHub(advisories=[advisory()], alerts_status=404)
    wire(monkeypatch, github)
    with pytest.raises(AssertionError, match="クローンまで進んだ"):
        ds.cmd_dependabot(dependabot_args())
    writes = [(m, p) for m, p in github.calls if m != "GET"]
    assert writes == [("PUT", f"repos/{ds.REPO}/vulnerability-alerts")]


def test_dependabot_does_not_enable_alerts_again_when_they_are_on(monkeypatch):
    github = FakeGitHub(advisories=[advisory()], alerts_status=204)
    wire(monkeypatch, github)
    with pytest.raises(AssertionError, match="クローンまで進んだ"):
        ds.cmd_dependabot(dependabot_args())
    assert not any(method != "GET" for method, _ in github.calls)


def test_the_declared_dependency_is_a_pinned_manifest_ci_does_not_install(tmp_path: Path):
    ds.declare("certifi", "2026.9.1")(tmp_path)
    text = (tmp_path / ds.MANIFEST).read_text(encoding="utf-8")
    assert text.endswith("certifi==2026.9.1\n")
    ci = (DEMO_REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert str(ds.MANIFEST) not in ci
    assert "pip install -r" not in ci


def test_patched_version_reads_none_when_no_fix_exists():
    assert ds.patched_version(advisory(patched=None), "certifi") is None
    assert ds.patched_version(advisory(), "CERTIFI") == "2026.10.18"


# ---- gh の応答の読み取り ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        ('HTTP/2.0 200 OK\r\nX: y\r\n\r\n[{"number": 1}]', (200, "")),  # 警告の一覧は配列
        ("HTTP/2.0 204 No Content\r\nX: y\r\n\r\n", (204, "")),
        (
            'HTTP/2.0 422 Unprocessable\r\nX: y\r\n\r\n{"message": "Review cannot be requested."}',
            (422, "Review cannot be requested."),
        ),
    ],
)
def test_gh_status_reads_arrays_empty_bodies_and_error_messages(monkeypatch, stdout, expected):
    done = subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")
    monkeypatch.setattr(ds.subprocess, "run", lambda *a, **kw: done)
    assert ds.gh_status("GET", "repos/x/y") == expected

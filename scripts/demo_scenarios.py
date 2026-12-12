"""デモ用リポジトリで、設計書 12.1 のシナリオを起こす（M7 の単位 B。設計書 20.13 から）。

対象は nomhiro/proactive-agent-demo だけ（他の repo は引数でも指定できない）。持ち主の操作は gh で
開発者本人として行う。ボットの操作（PR を作る、レビュアーを頼む）は、書き込み用の GitHub App の
installation token で行う。鍵は Key Vault（kva-）から開発者自身の ID で読んでメモリだけに置き、
token は `GitHubClient` の中に閉じる（表示も保存もしない）。

  seed-brief   朝の brief の材料を置く（マージ済みの PR、レビュー待ちのままの PR、期限が近い
               マイルストーンと open の Issue、担当者のいない P0）。何度実行しても増えない
  ci-fail      テストを落とす変更を PR にして main にマージする。main の CI が落ちる
  ci-revert    ci-fail の変更を revert の PR で戻す
  p0           担当者のいない P0 の Issue を作る
  dependabot   脆弱性の警告を有効にして、critical の助言がある依存を宣言する（--remove で外す）
  ask          チャットのスレッドにメンバーの依頼を送る（verify_demo.py の ask と同じ経路）
  status       open の PR、Issue、マイルストーン、警告、main の最新の CI を一覧する
  probe-reviewers  レビュー依頼の 422 を確かめる（設計書 20.14 の事実 a と b）

コミットの作者は GitHub の noreply アドレス（<id>+<login>@users.noreply.github.com）。私用のメール
アドレスは使わない。
使い方: uv run python scripts/demo_scenarios.py status
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import verify_demo
from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient
from azure.servicebus import ServiceBusClient

from proactive_agent import github_app as ga
from proactive_agent.config import CosmosSettings, Settings, load_azd_env
from proactive_agent.github_client import GitHubApiError, GitHubClient, make_client, new_http
from proactive_agent.registry import config_dir_from_env
from proactive_agent.store import Containers

REPO = "nomhiro/proactive-agent-demo"
OWNER = "nomhiro"
JST = timezone(timedelta(hours=9))
BASE = "main"

# 朝の brief の材料（seed-brief）。名前は固定で、あれば作らない（冪等）
MERGED_BRANCH = "seed/brief-merged-pr"
MERGED_TITLE = "レシート用に金額を ¥1,234 の形で整形する"
STALE_BRANCH = "seed/brief-stale-review"
STALE_TITLE = "使い方の文書を足す"
MILESTONE_TITLE = "v0.2"
MILESTONE_DUE = "2026-12-15T23:59:59Z"  # 月曜（12-14）の朝の brief から見て、あと 2 日ほど
MILESTONE_ISSUE_TITLE = "割引の上限をカテゴリごとに設定できるようにする"
P0_SEED_TITLE = "二重請求: 注文確定のリクエストを再送すると請求が 2 回立つ"

# テストを落とす変更。`apply_discount` の端数の扱いを変える（999 円の 10% 引きが 899 円になる）
CI_GOOD_LINE = "    return price - price * percent // 100"
CI_BAD_LINE = "    return price * (100 - percent) // 100"
PRICING = Path("src/shop/pricing.py")

# Dependabot の警告を起こす依存。助言 DB で、この版だけに critical が 1 件あり、修正版がある
DEFAULT_PACKAGE = "certifi"
DEFAULT_VERSION = "2026.9.1"
MANIFEST = Path("requirements.txt")
MANIFEST_HEADER = (
    "# デモ用の依存の宣言。どこからもインストールしない。\n"
    "# （CI が入れるのは pyproject.toml の extras だけ）\n"
    "# Dependabot の警告を起こすために宣言している。\n"
)

SEED_FILES: dict[str, dict[str, str]] = {
    MERGED_BRANCH: {
        "src/shop/receipt.py": (
            '"""レシートの表示用の整形。金額は整数の円。"""\n\n'
            "from __future__ import annotations\n\n\n"
            "def format_yen(amount: int) -> str:\n"
            '    """金額を `¥1,234` の形にする。負の金額は `-¥1,234`。"""\n'
            '    sign = "-" if amount < 0 else ""\n'
            '    return f"{sign}¥{abs(amount):,}"\n'
        ),
        "tests/test_receipt.py": (
            "from shop.receipt import format_yen\n\n\n"
            "def test_format_yen_groups_thousands():\n"
            '    assert format_yen(1234567) == "¥1,234,567"\n\n\n'
            "def test_format_yen_of_zero():\n"
            '    assert format_yen(0) == "¥0"\n\n\n'
            "def test_format_yen_of_a_negative_amount():\n"
            '    assert format_yen(-1500) == "-¥1,500"\n'
        ),
    },
    STALE_BRANCH: {
        "docs/usage.md": (
            "# 使い方\n\n"
            "`shop.pricing.total` は、明細の合計に割引を 1 回だけ適用する。\n\n"
            "```python\n"
            "from shop.pricing import total\n\n"
            "total([1000, 500, 500], 25)  # 1500\n"
            "```\n"
        ),
    },
}


def say(message: str) -> None:
    print(f"{datetime.now(UTC):%H:%M:%S}Z {message}", flush=True)


def in_contact_hours(now: datetime) -> bool:
    """charter の「連絡してよい時間は平日の 9 時から 19 時」（日本時間）。"""
    local = now.astimezone(JST)
    return local.weekday() < 5 and 9 <= local.hour < 19


def warn_if_outside_contact_hours() -> None:
    if not in_contact_hours(datetime.now(UTC)):
        say(
            "注意: いまは連絡してよい時間の外（平日の日本時間 9 時から 19 時）。起こしたイベントで"
            "エージェントは起きるが、チャットには投稿せず follow-up にする。"
        )


# ---- gh（持ち主の操作） ----------------------------------------------------------------------


def run(*cmd: str, cwd: Path | None = None, stdin: str | None = None) -> str:
    """外のコマンドを実行する。失敗したら、標準エラーの先頭だけ付けて止まる。"""
    done = subprocess.run(
        [shutil.which(cmd[0]) or cmd[0], *cmd[1:]],
        cwd=cwd,
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if done.returncode != 0:
        raise SystemExit(f"{cmd[0]} {cmd[1]} が失敗した: {done.stderr.strip()[:400]}")
    return done.stdout.strip()


def gh_api(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    """gh api。path は `repos/...` から。本文は JSON で標準入力から渡す（引数に載せない）。"""
    cmd = ["gh", "api", "-X", method, path]
    if body is not None:
        cmd += ["--input", "-"]
    out = run(*cmd, stdin=json.dumps(body) if body is not None else None)
    return json.loads(out) if out else None


def gh_status(method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, str]:
    """gh api を呼び、HTTP の状態と GitHub の message を返す（失敗を結果として見たいとき）。"""
    cmd = ["gh", "api", "-i", "-X", method, path]
    if body is not None:
        cmd += ["--input", "-"]
    done = subprocess.run(
        [shutil.which("gh") or "gh", *cmd[1:]],
        input=json.dumps(body) if body is not None else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    head, _, payload = done.stdout.replace("\r\n", "\n").partition("\n\n")
    status = int(head.split()[1]) if head.startswith("HTTP/") else 0
    try:
        body = json.loads(payload)
    except ValueError:
        return status, ""
    # 成功の応答は配列のこともある（警告の一覧）。message を持つのは失敗の応答だけ
    return status, str(body.get("message", ""))[:200] if isinstance(body, dict) else ""


def gh_pages(path: str) -> list[Any]:
    out = run("gh", "api", "--paginate", "--slurp", path)
    return [item for page in json.loads(out) for item in page]


def ensure_owner_account() -> str:
    """gh のログインが持ち主か。別のアカウントなら止まる（gh には 2 つのアカウントがある）。"""
    login = run("gh", "api", "user", "--jq", ".login")
    if login != OWNER:
        raise SystemExit(f"gh のログインが {login}。{OWNER} に切り替えてから実行する")
    return run("gh", "api", "user", "--jq", ".id")


# ---- ボットの操作（書き込み用 App） -------------------------------------------------------------


def bot_client() -> GitHubClient:
    """書き込み用 App のクライアント。鍵は Key Vault から、呼ぶときに読む。"""
    load_azd_env()
    ids = ga.load_ids_file(config_dir_from_env() / ga.APP_IDS_FILE)
    vault = SecretClient(os.environ["AZURE_APPS_KEY_VAULT_ENDPOINT"], DefaultAzureCredential())
    return make_client(ids["write"]["app_id"], lambda: ga.read_key(vault, "write"), new_http())


def bot_slug() -> str:
    ids = ga.load_ids_file(config_dir_from_env() / ga.APP_IDS_FILE)
    return str(ids["write"]["slug"])


def warm_ingest() -> None:
    """Ingest はコールドスタートが GitHub の 10 秒を超える（20.10）。webhook を出す前に温める。"""
    url = os.environ.get("AZURE_INGEST_URL", "").rstrip("/")
    if not url:
        return
    try:
        response = httpx.get(f"{url}/healthz", timeout=90)
        say(f"Ingest を温めた（HTTP {response.status_code}）")
    except httpx.HTTPError as e:
        say(f"Ingest を温められなかった（{type(e).__name__}）。webhook の配信を後で確かめる")


# ---- 作業用のクローン ------------------------------------------------------------------------


class Clone:
    """作業用のクローン。設定（user.name、user.email）はこのクローンだけに書く。"""

    def __init__(self, path: Path, login: str, user_id: str) -> None:
        self.path = path
        run("gh", "repo", "clone", REPO, str(path))
        run("git", "config", "user.name", login, cwd=path)
        run("git", "config", "user.email", f"{user_id}+{login}@users.noreply.github.com", cwd=path)

    def git(self, *args: str) -> str:
        return run("git", *args, cwd=self.path)

    def commit_branch(self, branch: str, message: str, edit: Callable[[Path], None]) -> str:
        """main から branch を切り、edit を適用して commit し、push する。変更が空なら止まる。"""
        self.git("fetch", "origin", BASE)
        self.git("checkout", "-B", branch, f"origin/{BASE}")
        edit(self.path)
        self.git("add", "-A")
        if not self.git("status", "--porcelain"):
            raise SystemExit("変更がない。すでにその状態になっている")
        self.git("commit", "-m", message)
        self.git("push", "-u", "origin", branch)
        return self.git("rev-parse", "HEAD")


@contextmanager
def clone_for(user_id: str) -> Iterator[Clone]:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        yield Clone(Path(tmp) / "clone", OWNER, user_id)


def write_files(files: dict[str, str]) -> Callable[[Path], None]:
    def edit(root: Path) -> None:
        for name, text in files.items():
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8", newline="\n")

    return edit


# ---- PR の部品 ----------------------------------------------------------------------------------


def find_pull(branch: str) -> dict[str, Any] | None:
    """head が branch の PR（状態を問わず、新しいもの）。"""
    found = gh_api("GET", f"repos/{REPO}/pulls?state=all&head={OWNER}:{branch}&per_page=5")
    return found[0] if found else None


def remote_branch_exists(clone: Clone, branch: str) -> bool:
    return bool(clone.git("ls-remote", "--heads", "origin", branch))


def open_pull_as_owner(branch: str, title: str, body: str) -> dict[str, Any]:
    return gh_api(
        "POST", f"repos/{REPO}/pulls", {"title": title, "head": branch, "base": BASE, "body": body}
    )


def merge_pull(number: int) -> None:
    gh_api("PUT", f"repos/{REPO}/pulls/{number}/merge", {"merge_method": "squash"})
    status, _ = gh_status("DELETE", f"repos/{REPO}/git/refs/heads/{pull_branch(number)}")
    say(f"PR #{number} をマージした（ブランチの削除は HTTP {status}）")


def pull_branch(number: int) -> str:
    return str(gh_api("GET", f"repos/{REPO}/pulls/{number}")["head"]["ref"])


def stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%d-%H%M")


def pr_flow(
    clone: Clone, branch: str, title: str, body: str, message: str, edit: Callable[[Path], None]
) -> int:
    """持ち主の PR を作ってマージする。途中まで進んでいれば続きから（冪等）。PR の番号を返す。"""
    existing = find_pull(branch)
    if existing and existing["merged_at"]:
        say(f"PR #{existing['number']}「{title}」はマージ済み")
        return int(existing["number"])
    if not existing:
        if not remote_branch_exists(clone, branch):
            clone.commit_branch(branch, message, edit)
        existing = open_pull_as_owner(branch, title, body)
        say(f"PR #{existing['number']}「{title}」を作った")
    merge_pull(int(existing["number"]))
    return int(existing["number"])


# ---- seed-brief --------------------------------------------------------------------------------


def seed_milestone() -> int:
    for milestone in gh_api("GET", f"repos/{REPO}/milestones?state=all&per_page=100"):
        if milestone["title"] == MILESTONE_TITLE:
            say(f"マイルストーン {MILESTONE_TITLE} #{milestone['number']} はある")
            return int(milestone["number"])
    made = gh_api(
        "POST",
        f"repos/{REPO}/milestones",
        {
            "title": MILESTONE_TITLE,
            "due_on": MILESTONE_DUE,
            "description": "次のリリース。期限は 12-15。",
        },
    )
    say(f"マイルストーン {MILESTONE_TITLE} #{made['number']} を作った（期限 {MILESTONE_DUE}）")
    return int(made["number"])


def find_issue(title: str) -> dict[str, Any] | None:
    for issue in gh_pages(f"repos/{REPO}/issues?state=all&per_page=100"):
        if issue["title"] == title and "pull_request" not in issue:
            return issue
    return None


def ensure_issue(title: str, body: str, **fields: Any) -> int:
    existing = find_issue(title)
    if existing:
        say(f"Issue #{existing['number']}「{title}」はある（{existing['state']}）")
        return int(existing["number"])
    made = gh_api("POST", f"repos/{REPO}/issues", {"title": title, "body": body, **fields})
    say(f"Issue #{made['number']}「{title}」を作った")
    return int(made["number"])


def seed_stale_review(clone: Clone, bot: GitHubClient) -> int:
    """書き込み用 App が作者の PR を作り、持ち主をレビュアーに頼む（止まったレビューの場面）。

    ブランチは持ち主が push する（App は Contents の write を持たない）。PR の作者は自分を
    レビュアーにできない（20.14 の事実 b）ので、作者をボットにして持ち主を頼む。"""
    if not remote_branch_exists(clone, STALE_BRANCH) and not find_pull(STALE_BRANCH):
        clone.commit_branch(
            STALE_BRANCH, "使い方の文書を足す", write_files(SEED_FILES[STALE_BRANCH])
        )
    pull = find_pull(STALE_BRANCH)
    if pull is None:
        pull = bot.post(
            REPO,
            "/pulls",
            {
                "title": STALE_TITLE,
                "head": STALE_BRANCH,
                "base": BASE,
                "body": "`docs/usage.md` を足す。レビューをお願いします。",
            },
        )
        say(f"PR #{pull['number']}「{STALE_TITLE}」をボットとして作った")
    number = int(pull["number"])
    current = bot.get(REPO, f"/pulls/{number}")
    if OWNER not in [u["login"] for u in current["requested_reviewers"]]:
        bot.post(REPO, f"/pulls/{number}/requested_reviewers", {"reviewers": [OWNER]})
        say(f"PR #{number} のレビュアーに {OWNER} を頼んだ（ボットとして）")
    else:
        say(f"PR #{number} は {OWNER} のレビュー待ち")
    return number


def cmd_seed_brief(args: argparse.Namespace) -> None:
    user_id = ensure_owner_account()
    bot = bot_client()
    warn_if_outside_contact_hours()
    warm_ingest()
    with clone_for(user_id) as clone:
        merged = pr_flow(
            clone,
            MERGED_BRANCH,
            MERGED_TITLE,
            "`shop.receipt.format_yen` を足す。テストつき。",
            MERGED_TITLE,
            write_files(SEED_FILES[MERGED_BRANCH]),
        )
        stale = seed_stale_review(clone, bot)
    milestone = seed_milestone()
    due = ensure_issue(
        MILESTONE_ISSUE_TITLE,
        "カテゴリごとに割引率の上限を決められるようにする。まだ着手していない。",
        milestone=milestone,
        labels=["enhancement"],
        assignees=[OWNER],
    )
    p0 = ensure_issue(
        P0_SEED_TITLE,
        "同じ注文確定のリクエストを再送すると、まれに請求が 2 回立つ。原因は未確定。",
        labels=["P0"],
    )
    say(f"seed 済み: マージ済み PR #{merged}、レビュー待ち PR #{stale}、")
    say(f"  マイルストーン #{milestone} と Issue #{due}、P0 の Issue #{p0}")


# ---- ci-fail、ci-revert ------------------------------------------------------------------------


def current_pricing(clone: Clone) -> str:
    return (clone.path / PRICING).read_text(encoding="utf-8")


def break_pricing(root: Path) -> None:
    path = root / PRICING
    text = path.read_text(encoding="utf-8")
    if CI_GOOD_LINE not in text:
        raise SystemExit(f"{PRICING} に想定の行がない。すでに壊れているか、変わっている")
    path.write_text(text.replace(CI_GOOD_LINE, CI_BAD_LINE), encoding="utf-8", newline="\n")


def cmd_ci_fail(args: argparse.Namespace) -> None:
    user_id = ensure_owner_account()
    warn_if_outside_contact_hours()
    warm_ingest()
    with clone_for(user_id) as clone:
        if CI_BAD_LINE in current_pricing(clone):
            raise SystemExit("main はすでに壊れている。先に ci-revert を実行する")
        number = pr_flow(
            clone,
            f"scenario/ci-fail-{stamp()}",
            "割引の計算を整数の掛け算にそろえる",
            "`apply_discount` を掛け算 1 回にする。",
            "割引の計算を整数の掛け算にそろえる",
            break_pricing,
        )
    say(f"PR #{number} をマージした。main の CI が落ちるはず（`status` で見る）")


def cmd_ci_revert(args: argparse.Namespace) -> None:
    user_id = ensure_owner_account()
    warm_ingest()
    merged = [
        p
        for p in gh_api("GET", f"repos/{REPO}/pulls?state=closed&per_page=50")
        if p["merged_at"] and p["head"]["ref"].startswith("scenario/ci-fail-")
    ]
    if not merged:
        raise SystemExit("戻す ci-fail の PR が見つからない")
    target = max(merged, key=lambda p: p["merged_at"])
    with clone_for(user_id) as clone:
        if CI_BAD_LINE not in current_pricing(clone):
            raise SystemExit("main はすでに戻っている")
        sha = target["merge_commit_sha"]
        number = pr_flow(
            clone,
            f"scenario/ci-revert-{stamp()}",
            f"revert: PR #{target['number']}（割引の計算を戻す）",
            f"PR #{target['number']} でテストが落ちたので戻す。",
            f"Revert of #{target['number']}",
            lambda root: run("git", "revert", "--no-commit", sha, cwd=root),
        )
    say(f"PR #{number} をマージした。main の CI が緑に戻るはず")


# ---- p0、dependabot ---------------------------------------------------------------------------


def cmd_p0(args: argparse.Namespace) -> None:
    ensure_owner_account()
    warn_if_outside_contact_hours()
    warm_ingest()
    title = args.title or f"P0: 決済 API が 500 を返す（{datetime.now(JST):%m/%d %H:%M}）"
    if find_issue(title):
        raise SystemExit(f"同じ題名の Issue がすでにある: {title}")
    number = ensure_issue(
        title, "本番の決済 API が、断続的に 500 を返している。影響の範囲は未確認。", labels=["P0"]
    )
    say(f"担当者のいない P0 の Issue #{number} を作った")


def critical_advisories(package: str, version: str) -> list[dict[str, Any]]:
    """GitHub Advisory DB で、この版に当たる critical の助言（reviewed）。"""
    found = gh_api(
        "GET",
        f"advisories?ecosystem=pip&affects={package}@{version}&severity=critical"
        "&type=reviewed&per_page=100",
    )
    return [a for a in found if a.get("severity") == "critical"]


def patched_version(advisory: dict[str, Any], package: str) -> str | None:
    for v in advisory.get("vulnerabilities", []):
        if v["package"]["name"].lower() == package.lower():
            return v.get("first_patched_version")
    return None


def declare(package: str, version: str) -> Callable[[Path], None]:
    def edit(root: Path) -> None:
        (root / MANIFEST).write_text(
            f"{MANIFEST_HEADER}{package}=={version}\n", encoding="utf-8", newline="\n"
        )

    return edit


def cmd_dependabot(args: argparse.Namespace) -> None:
    user_id = ensure_owner_account()
    if args.remove:
        remove_declaration(user_id)
        return
    advisories = critical_advisories(args.package, args.version)
    if not advisories:
        raise SystemExit(f"{args.package}=={args.version} に当たる critical の助言がない")
    for a in advisories:
        say(
            f"助言 {a['ghsa_id']} {a.get('cve_id')} critical。"
            f"修正版 {patched_version(a, args.package) or 'なし'}"
        )
    if len(advisories) > 1:
        say(f"警告: critical の助言が {len(advisories)} 件。警告もその数だけ立ち、wake も増える")
    # Dependabot の security update（修正の PR を自動で作る機能）は有効にしない。有効なら止まる
    fixes = gh_api("GET", f"repos/{REPO}/automated-security-fixes")
    if fixes.get("enabled"):
        raise SystemExit("automated-security-fixes が有効。承認なしには変えないので止まる")
    status, _ = gh_status("GET", f"repos/{REPO}/vulnerability-alerts")
    if status == 204:
        say("脆弱性の警告はすでに有効")
    else:
        status, message = gh_status("PUT", f"repos/{REPO}/vulnerability-alerts")
        say(f"脆弱性の警告を有効にした（HTTP {status} {message}）")
    warn_if_outside_contact_hours()
    warm_ingest()
    with clone_for(user_id) as clone:
        existing = (clone.path / MANIFEST).exists()
        if existing and args.package in (clone.path / MANIFEST).read_text(encoding="utf-8"):
            raise SystemExit(f"{MANIFEST} にすでに {args.package} がある。--remove で外す")
        number = pr_flow(
            clone,
            f"scenario/dependabot-{stamp()}",
            f"{args.package} を {args.version} で宣言する",
            f"`{MANIFEST}` に `{args.package}=={args.version}` を宣言する。",
            f"{args.package} を {args.version} で宣言する",
            declare(args.package, args.version),
        )
    say(f"PR #{number} をマージした。依存グラフの更新のあと、警告が立つはず（`status` で見る）")


def remove_declaration(user_id: str) -> None:
    with clone_for(user_id) as clone:
        if not (clone.path / MANIFEST).exists():
            raise SystemExit(f"{MANIFEST} がない")
        number = pr_flow(
            clone,
            f"scenario/dependabot-remove-{stamp()}",
            "デモ用の依存の宣言を外す",
            f"`{MANIFEST}` を消す。警告は fixed になる。",
            "デモ用の依存の宣言を外す",
            lambda root: (root / MANIFEST).unlink(),
        )
    say(f"PR #{number} をマージした。警告は fixed か closed になるはず")


# ---- ask ---------------------------------------------------------------------------------------


def cmd_ask(args: argparse.Namespace) -> None:
    """verify_demo.py の ask をそのまま使う（チャットの記録と inbox への送信）。"""
    load_azd_env()
    credential = DefaultAzureCredential()
    containers = Containers(CosmosSettings.from_env(), credential)
    sb = ServiceBusClient(Settings.from_env().servicebus_fqdn, credential)
    try:
        verify_demo.cmd_ask(
            containers,
            sb,
            argparse.Namespace(
                text=args.text,
                thread_key=args.thread_key or f"b2-{uuid.uuid4().hex[:8]}",
                minutes=args.minutes,
            ),
        )
    finally:
        sb.close()


# ---- status ------------------------------------------------------------------------------------


def age_minutes(timestamp: str) -> int:
    then = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    return int((datetime.now(UTC) - then).total_seconds() // 60)


def cmd_status(args: argparse.Namespace) -> None:
    ensure_owner_account()
    say(f"== {REPO}")
    pulls = gh_api("GET", f"repos/{REPO}/pulls?state=open&per_page=50")
    say(f"open の PR {len(pulls)} 件")
    for p in pulls:
        reviewers = [u["login"] for u in p["requested_reviewers"]]
        say(
            f"  #{p['number']} {p['title']} 作者={p['user']['login']} レビュー待ち={reviewers} "
            f"作成から {age_minutes(p['created_at'])} 分"
        )
    issues = [
        i
        for i in gh_pages(f"repos/{REPO}/issues?state=open&per_page=100")
        if "pull_request" not in i
    ]
    say(f"open の Issue {len(issues)} 件")
    for i in issues:
        milestone = (i.get("milestone") or {}).get("title")
        say(
            f"  #{i['number']} {i['title']} ラベル={[x['name'] for x in i['labels']]} "
            f"担当={[u['login'] for u in i['assignees']]} マイルストーン={milestone}"
        )
    for m in gh_api("GET", f"repos/{REPO}/milestones?state=open"):
        say(
            f"マイルストーン #{m['number']} {m['title']} 期限={m['due_on']} open={m['open_issues']}"
        )
    code, message = gh_status("GET", f"repos/{REPO}/dependabot/alerts?state=open")
    if code == 200:
        alerts = gh_api("GET", f"repos/{REPO}/dependabot/alerts?state=open")
        say(f"open の警告 {len(alerts)} 件")
        for a in alerts:
            adv = a["security_advisory"]
            fixed = (a["security_vulnerability"].get("first_patched_version") or {}).get(
                "identifier"
            )
            say(
                f"警告 #{a['number']} {adv['severity']} {a['dependency']['package']['name']} "
                f"{adv['ghsa_id']} 修正版={fixed}"
            )
    else:
        say(f"警告を読めない（HTTP {code} {message}）")
    runs = gh_api("GET", f"repos/{REPO}/actions/workflows/ci.yml/runs?branch={BASE}&per_page=1")[
        "workflow_runs"
    ]
    for r in runs:
        say(f"main の最新の CI: run {r['id']} {r['status']}/{r['conclusion']} {r['head_sha'][:7]}")


# ---- probe-reviewers（設計書 20.14 の事実 a と b） ----------------------------------------------


def cmd_probe_reviewers(args: argparse.Namespace) -> None:
    """持ち主の使い捨ての PR で、自分をレビュアーに頼む（b）。終わったら閉じて、ブランチを消す。

    (a)（ボットが持ち主の push したブランチから PR を作り、持ち主を頼む）は seed-brief が行う。"""
    user_id = ensure_owner_account()
    warm_ingest()
    branch = f"scenario/probe-reviewers-{stamp()}"
    with clone_for(user_id) as clone:
        clone.commit_branch(
            branch, "probe", write_files({"docs/probe.md": f"probe {uuid.uuid4().hex[:8]}\n"})
        )
    pull = open_pull_as_owner(
        branch, "probe: レビュアーの依頼の確認（すぐ閉じる）", "確認用。閉じる。"
    )
    number = pull["number"]
    status, message = gh_status(
        "POST", f"repos/{REPO}/pulls/{number}/requested_reviewers", {"reviewers": [OWNER]}
    )
    say(f"b: PR の作者 {OWNER} が自分をレビュアーに頼む → HTTP {status} {message!r}")
    gh_api("PATCH", f"repos/{REPO}/pulls/{number}", {"state": "closed"})
    gh_status("DELETE", f"repos/{REPO}/git/refs/heads/{branch}")
    say(f"PR #{number} を閉じて、ブランチを消した")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("seed-brief").set_defaults(run=cmd_seed_brief)
    sub.add_parser("ci-fail").set_defaults(run=cmd_ci_fail)
    sub.add_parser("ci-revert").set_defaults(run=cmd_ci_revert)
    p0 = sub.add_parser("p0")
    p0.add_argument("--title", default="")
    p0.set_defaults(run=cmd_p0)
    dep = sub.add_parser("dependabot")
    dep.add_argument("--package", default=DEFAULT_PACKAGE)
    dep.add_argument("--version", default=DEFAULT_VERSION)
    dep.add_argument("--remove", action="store_true", help="宣言を外す（警告は fixed になる）")
    dep.set_defaults(run=cmd_dependabot)
    ask = sub.add_parser("ask")
    ask.add_argument("--text", required=True)
    ask.add_argument("--thread-key", default="")
    ask.add_argument("--minutes", type=float, default=10)
    ask.set_defaults(run=cmd_ask)
    sub.add_parser("status").set_defaults(run=cmd_status)
    sub.add_parser("probe-reviewers").set_defaults(run=cmd_probe_reviewers)
    args = parser.parse_args()
    try:
        args.run(args)
    except GitHubApiError as e:
        sys.exit(f"GitHub の失敗: {e}")


if __name__ == "__main__":
    main()

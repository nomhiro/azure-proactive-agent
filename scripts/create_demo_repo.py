"""デモ用の公開リポジトリ（demo/github-repo/ の内容）を GitHub に作って push する（設計書 20章）。

gh でログインしている自分のアカウントに、公開リポジトリを作る（なければ）。コミットの作者は、
私用のメールアドレスではなく GitHub の noreply アドレスにする（<id>+<login>@users.noreply...）。
作業用のクローンは一時フォルダーに作り、設定（user.name、user.email）はそのクローンだけに書く。
何度実行しても、内容が同じなら何もしない（空のコミットは作らない）。

使い方: uv run python scripts/create_demo_repo.py [--repo nomhiro/proactive-agent-demo]
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import tempfile
from pathlib import Path

SOURCE = Path(__file__).resolve().parent.parent / "demo" / "github-repo"
DESCRIPTION = "azure-proactive-agent のデモ用リポジトリ（エージェントが見張る対象）"
MESSAGE = "デモ用のパッケージと CI を置く"


def run(*cmd: str, cwd: Path | None = None) -> str:
    done = subprocess.run(
        cmd, cwd=cwd, check=True, capture_output=True, text=True, encoding="utf-8"
    )
    return done.stdout.strip()


def repo_exists(repo: str) -> bool:
    return subprocess.run(["gh", "repo", "view", repo], capture_output=True).returncode == 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", default="nomhiro/proactive-agent-demo")
    args = parser.parse_args()

    login = run("gh", "api", "user", "--jq", ".login")
    user_id = run("gh", "api", "user", "--jq", ".id")
    if args.repo.split("/")[0] != login:
        raise SystemExit(f"{args.repo} の持ち主が、gh のログイン {login} と違う")
    email = f"{user_id}+{login}@users.noreply.github.com"

    if not repo_exists(args.repo):
        run("gh", "repo", "create", args.repo, "--public", "--description", DESCRIPTION)
        print(f"作った: {args.repo}（公開）")

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / "clone"
        run("gh", "repo", "clone", args.repo, str(work))
        run("git", "config", "user.name", login, cwd=work)
        run("git", "config", "user.email", email, cwd=work)
        run("git", "checkout", "-B", "main", cwd=work)
        for item in work.iterdir():
            if item.name != ".git":
                shutil.rmtree(item) if item.is_dir() else item.unlink()
        shutil.copytree(SOURCE, work, dirs_exist_ok=True)
        run("git", "add", "-A", cwd=work)
        if not run("git", "status", "--porcelain", cwd=work):
            print("変更なし")
            return
        run("git", "commit", "-m", MESSAGE, cwd=work)
        run("git", "push", "-u", "origin", "main", cwd=work)
        print(f"push した: {run('git', 'rev-parse', '--short', 'HEAD', cwd=work)} 作者 {email}")


if __name__ == "__main__":
    main()

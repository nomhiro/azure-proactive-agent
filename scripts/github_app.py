"""GitHub App の作成と確認（設計書 20章）。秘密の値は表示しない（名前、ID、長さだけ出す）。

  manifest --app read|write [--serve]   manifest の自動送信フォームを作る。--serve はローカルで待つ
  convert  --app read|write --code ...  manifest の code を変換し、秘密を Key Vault に直接書く
  check    [--app read|write] [--probe-write]  インストール先とリポジトリ、権限を調べる
  deliveries [--limit N]  読み取り用 App の webhook の配信履歴（Ingest が返した HTTP の状態）
  redeliver --id N        失敗した配信を再配信する（眠っていた Ingest で失われた webhook の回復）

作成とインストールは、人がブラウザーで GitHub の画面を操作する。手順は設計書 20.3。
使い方: uv run python scripts/github_app.py manifest --app read --serve
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import httpx
from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient

from proactive_agent import github_app as ga
from proactive_agent.config import load_azd_env
from proactive_agent.gateway import GITHUB_SOURCE
from proactive_agent.registry import config_dir_from_env, load_config

OUT_DIR = Path(".github-app")  # .gitignore 済み。フォームの HTML だけを置く（秘密は置かない）


def vaults() -> tuple[SecretClient, SecretClient]:
    """(鍵の vault kva-、webhook の秘密の vault kv-)。"""
    credential = DefaultAzureCredential()
    return (
        SecretClient(os.environ["AZURE_APPS_KEY_VAULT_ENDPOINT"], credential),
        SecretClient(os.environ["AZURE_KEY_VAULT_ENDPOINT"], credential),
    )


def convert(app: ga.AppKind, code: str) -> None:
    config_dir = config_dir_from_env()
    secret_name = load_config(config_dir).sources.sources[GITHUB_SOURCE].secret_name
    apps_vault, webhook_vault = vaults()
    with httpx.Client(timeout=30) as client:
        conversion = ga.convert_manifest(client, code)
    ids = ga.store_conversion(
        app,
        conversion,
        apps_vault=apps_vault,
        webhook_vault=webhook_vault,
        webhook_secret_name=secret_name,
    )
    del conversion  # 秘密を持つ辞書は、ここで手放す
    ids_file = config_dir / ga.APP_IDS_FILE
    ga.record_ids(ids_file, app, ids)
    print(f"{app} App: id={ids.app_id} slug={ids.slug} client_id={ids.client_id}")
    print(f"識別子を {ids_file} に書いた（秘密ではない）")
    print(f"インストール: {ids.html_url}/installations/new")


def cmd_manifest(args: argparse.Namespace) -> None:
    config = load_config(config_dir_from_env())
    state = ga.new_state()
    manifest = ga.build_manifest(
        args.app,
        owner=args.owner,
        repo=args.repo,
        ingest_url=os.environ["AZURE_INGEST_URL"],
        events=ga.webhook_events(config.sources),
        redirect_url=ga.callback_url(args.port),
    )
    page = ga.manifest_page(manifest, state)
    OUT_DIR.mkdir(exist_ok=True)
    path = (OUT_DIR / f"{args.app}-manifest.html").resolve()
    path.write_text(page, encoding="utf-8")
    print(f"manifest のフォーム: {path}")
    print(f"name={manifest['name']} public={manifest['public']}")
    print(f"redirect_url={manifest['redirect_url']}")
    print(f"permissions={manifest['default_permissions']}")
    print(f"webhook={manifest.get('hook_attributes', 'なし')}")
    print(f"events={manifest.get('default_events', 'なし')}")
    if not args.serve:
        print(
            "フォームをブラウザーで開いて「Create GitHub App」を押す。リダイレクト先の "
            "?code=...&state=... の code を、1 時間以内に convert に渡す"
        )
        return
    print(f"待っている: ブラウザーで http://localhost:{args.port}/ を開く。code を受けたら変換する")
    result = ga.serve_once(page, state, args.port)
    if result.code is None:
        sys.exit(f"code を受けられなかった: {result.error}")
    print(f"code を受けた（{len(result.code)} 文字）")
    convert(args.app, result.code)


def cmd_convert(args: argparse.Namespace) -> None:
    convert(args.app, args.code)


def cmd_check(args: argparse.Namespace) -> None:
    ids_file = config_dir_from_env() / ga.APP_IDS_FILE
    known = ga.load_ids_file(ids_file)
    apps_vault, _ = vaults()
    failed = False
    for app in [args.app] if args.app else ["read", "write"]:
        print(f"== {app}")
        if app not in known:
            print(f"{ids_file} に {app} がない（convert がまだ）")
            failed = True
            continue
        pem = ga.read_key(apps_vault, app)
        with httpx.Client(timeout=30) as client:
            report = ga.check_app(
                client,
                app,
                known[app]["app_id"],
                pem,
                probe_write=args.probe_write and app == "read",
            )
        del pem
        print("\n".join(report.lines))
        for problem in report.problems:
            print(f"問題: {problem}")
        failed = failed or bool(report.problems)
    sys.exit(1 if failed else 0)


def cmd_deliveries(args: argparse.Namespace) -> None:
    known = ga.load_ids_file(config_dir_from_env() / ga.APP_IDS_FILE)
    apps_vault, _ = vaults()
    pem = ga.read_key(apps_vault, "read")
    with httpx.Client(timeout=30) as client:
        found = ga.list_hook_deliveries(client, known["read"]["app_id"], pem, limit=args.limit)
    del pem
    for d in found:
        print(
            f"{d.delivered_at} id={d.id} guid={d.guid} {d.event}.{d.action or '-'} "
            f"HTTP {d.status_code} {d.status}{' (redelivery)' if d.redelivery else ''}"
        )
    codes: dict[int, int] = {}
    for d in found:
        codes[d.status_code] = codes.get(d.status_code, 0) + 1
    print(f"{len(found)} 件。状態ごとの件数: {dict(sorted(codes.items()))}")


def cmd_redeliver(args: argparse.Namespace) -> None:
    known = ga.load_ids_file(config_dir_from_env() / ga.APP_IDS_FILE)
    apps_vault, _ = vaults()
    pem = ga.read_key(apps_vault, "read")
    with httpx.Client(timeout=30) as client:
        ga.redeliver(client, known["read"]["app_id"], pem, args.id)
    del pem
    print(f"配信 {args.id} の再配信を GitHub に頼んだ（202）")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    manifest = sub.add_parser("manifest")
    manifest.add_argument("--app", choices=["read", "write"], required=True)
    manifest.add_argument("--owner", default="nomhiro")
    manifest.add_argument("--repo", default="proactive-agent-demo")
    manifest.add_argument("--port", type=int, default=ga.DEFAULT_CALLBACK_PORT)
    manifest.add_argument("--serve", action="store_true")
    manifest.set_defaults(run=cmd_manifest)
    conv = sub.add_parser("convert")
    conv.add_argument("--app", choices=["read", "write"], required=True)
    conv.add_argument("--code", required=True)
    conv.set_defaults(run=cmd_convert)
    check = sub.add_parser("check")
    check.add_argument("--app", choices=["read", "write"])
    check.add_argument("--probe-write", action="store_true")
    check.set_defaults(run=cmd_check)
    deliveries = sub.add_parser("deliveries")
    deliveries.add_argument("--limit", type=int, default=30)
    deliveries.set_defaults(run=cmd_deliveries)
    redeliver = sub.add_parser("redeliver")
    redeliver.add_argument("--id", type=int, required=True)
    redeliver.set_defaults(run=cmd_redeliver)
    args = parser.parse_args()
    load_azd_env()
    args.run(args)


if __name__ == "__main__":
    main()

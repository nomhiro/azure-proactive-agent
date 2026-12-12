"""メンバー表（Cosmos DB の members）に、プロジェクトのメンバーとロールを登録する（管理者の作業）。

承認の関所（worker）は、この表で「承認を押した人が、その操作の承認者のロールを持つか」を確かめる。
使えるロールは config/approvals.yaml の roles。

  add     メンバーを登録する（同じ ID なら、ロールを置き換える）。ロールなしで登録もできる
  remove  メンバーの行を消す
  list    プロジェクトのメンバーを一覧する

`--me` は、az login で入っている自分の Entra オブジェクト ID を、実行のたびに引いて使う。
oid は画面に全体を出さない（先頭の数文字だけ）。表示名は引かない。--name で付ける。

使い方:
  uv run python scripts/members.py add --project verify-m5 --me --role leader
  uv run python scripts/members.py add --project verify-m5 --me            # ロールなし
  uv run python scripts/members.py remove --project verify-m5 --me
  uv run python scripts/members.py list --project verify-m5
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime

from azure.identity import DefaultAzureCredential

from proactive_agent.approvals import load_approvals, mask_actor
from proactive_agent.config import CosmosSettings, load_azd_env
from proactive_agent.identity import signed_in_oid
from proactive_agent.registry import config_dir_from_env
from proactive_agent.store import Containers
from proactive_agent.tools import GATED_TOOLS


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["add", "remove", "list"])
    parser.add_argument("--project", required=True)
    who = parser.add_mutually_exclusive_group()
    who.add_argument("--me", action="store_true", help="az login の本人（実行時に引く）")
    who.add_argument("--member-id", help="Entra のオブジェクト ID")
    parser.add_argument("--name", default="member", help="表示名（oid の人の名前は引かない）")
    parser.add_argument("--role", action="append", default=[], help="ロール（複数可）")
    args = parser.parse_args()

    load_azd_env()
    credential = DefaultAzureCredential()
    members = Containers(CosmosSettings.from_env(), credential).members

    if args.command == "list":
        found = members.list(args.project)
        for m in found:
            print(
                f"{mask_actor(m.id)}  name={m.name!r}  roles={m.roles}  updated={m.updated_at:%T}Z"
            )
        print(f"{args.project}: {len(found)} 人")
        return

    if args.me:
        member_id = signed_in_oid()
    elif args.member_id:
        member_id = args.member_id
    else:
        sys.exit("--me か --member-id を指定する")

    if args.command == "add":
        allowed = load_approvals(config_dir_from_env(), GATED_TOOLS).roles
        unknown = sorted(set(args.role) - allowed)
        if unknown:
            sys.exit(f"roles にないロール: {unknown}（config/approvals.yaml: {sorted(allowed)}）")
        member = members.put(
            args.project, member_id, args.name, sorted(set(args.role)), datetime.now(UTC)
        )
        print(f"登録した: {args.project} {mask_actor(member.id)} roles={member.roles}")
    else:
        removed = members.remove(args.project, member_id)
        print(f"{'消した' if removed else '行がなかった'}: {args.project} {mask_actor(member_id)}")


if __name__ == "__main__":
    main()

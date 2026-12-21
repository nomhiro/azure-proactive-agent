"""模擬の次の日を仕込む前に、前の日にエージェントが持ち越す状態を片付ける（設計書 21.19）。

模擬は毎日同じ S1 を流し直す。前の日のチャットのスレッド、エージェントのノート、タイマー、
未読の pending が残っていると、エージェントはそれを読んで「続きの案件」と扱い、
その日の判定が測れなくなる（12-21 に起きた）。

消すもの（プロジェクトの分だけ）:
- Cosmos の chat（スレッドと書き込み）、timers、pending
- Blob の memory の <tenant>/<project>/ 以下。charter.md は残す

残すもの: decisions、runs、outbox、event_archive（記録）、members、rulesets、workplace。

既定は書き出しだけ。--apply を付けると、書き出したあとで消す。
書き出し先は --out のフォルダー（chat.json、timers.json、pending.json、memory/ 以下）。

使い方: uv run python scripts/reset_sim_day.py --out <フォルダー> [--apply]
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from azure.cosmos import CosmosClient
from azure.identity import DefaultAzureCredential
from azure.storage.blob import BlobServiceClient

from proactive_agent.config import CosmosSettings, Settings, load_azd_env

TENANT = "contoso"
PROJECT = "k2-door"
CONTAINERS = ("chat", "timers", "pending")
KEEP_BLOBS = ("charter.md",)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--apply", action="store_true", help="書き出したあとで消す")
    args = parser.parse_args()

    load_azd_env()
    credential = DefaultAzureCredential()
    cosmos = CosmosSettings.from_env()
    database = CosmosClient(cosmos.endpoint, credential).get_database_client(cosmos.database)
    settings = Settings.from_env()
    memory = BlobServiceClient(settings.blob_endpoint, credential=credential).get_container_client(
        settings.memory_container
    )
    args.out.mkdir(parents=True, exist_ok=True)

    for name in CONTAINERS:
        container = database.get_container_client(name)
        docs = list(container.query_items("SELECT * FROM c", partition_key=PROJECT))
        (args.out / f"{name}.json").write_text(
            json.dumps(docs, ensure_ascii=False, indent=1, default=str), encoding="utf-8"
        )
        if args.apply:
            for doc in docs:
                container.delete_item(doc["id"], partition_key=PROJECT)
        print(f"{name}: {len(docs)} 件{'を消した' if args.apply else ''}")

    prefix = f"{TENANT}/{PROJECT}/"
    blobs = [b.name for b in memory.list_blobs(name_starts_with=prefix)]
    targets = [n for n in blobs if n.removeprefix(prefix) not in KEEP_BLOBS]
    for name in targets:
        path = args.out / "memory" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(memory.download_blob(name).readall())
        if args.apply:
            memory.delete_blob(name)
    done = "を消した" if args.apply else ""
    print(f"memory: {len(targets)} 件{done}（残す: {', '.join(KEEP_BLOBS)}）")


if __name__ == "__main__":
    main()

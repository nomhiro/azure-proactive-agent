"""デモ用の memory（demo/memory 以下）を Blob Storage の memory コンテナーに置く。

charter.md はエージェントが書けないファイルなので、プロジェクトのオーナーの作業として
ここから直接置く。既にあるファイルは、--overwrite を付けない限り上書きしない。

--only で、置くファイルを名前で絞る（例: --only contoso/demo/charter.md）。
--overwrite と一緒に使えば、エージェントが書いた index.md などを巻き込まずに、charter だけを
置き直せる。

使い方: uv run python scripts/seed_memory.py [--overwrite] [--only <name>]...
"""

from __future__ import annotations

import argparse
from pathlib import Path

from azure.identity import DefaultAzureCredential
from azure.storage.blob import BlobServiceClient

from proactive_agent.config import Settings, load_azd_env
from proactive_agent.memory import BlobStore

DEMO_DIR = Path(__file__).resolve().parent.parent / "demo" / "memory"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--only", action="append", default=[], help="置くファイルの名前（複数可）")
    args = parser.parse_args()

    load_azd_env()
    settings = Settings.from_env()
    service = BlobServiceClient(settings.blob_endpoint, credential=DefaultAzureCredential())
    store = BlobStore(service.get_container_client(settings.memory_container))
    for path in sorted(DEMO_DIR.rglob("*.md")):
        name = path.relative_to(DEMO_DIR).as_posix()
        if args.only and name not in args.only:
            continue
        if store.get(name) is not None and not args.overwrite:
            print(f"skip（既にある）: {name}")
            continue
        store.put(name, path.read_text(encoding="utf-8"))
        print(f"置いた: {name}")


if __name__ == "__main__":
    main()

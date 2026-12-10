"""デモ用の memory（demo/memory 以下）を Blob Storage の memory コンテナーに置く。

charter.md はエージェントが書けないファイルなので、プロジェクトのオーナーの作業として
ここから直接置く。既にあるファイルは、--overwrite を付けない限り上書きしない。

使い方: uv run python scripts/seed_memory.py [--overwrite]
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
    args = parser.parse_args()

    load_azd_env()
    settings = Settings.from_env()
    service = BlobServiceClient(settings.blob_endpoint, credential=DefaultAzureCredential())
    store = BlobStore(service.get_container_client(settings.memory_container))
    for path in sorted(DEMO_DIR.rglob("*.md")):
        name = path.relative_to(DEMO_DIR).as_posix()
        if store.get(name) is not None and not args.overwrite:
            print(f"skip（既にある）: {name}")
            continue
        store.put(name, path.read_text(encoding="utf-8"))
        print(f"置いた: {name}")


if __name__ == "__main__":
    main()

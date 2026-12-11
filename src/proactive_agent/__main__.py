"""コンテナーの入口。PROACTIVE_ROLE（worker、ingest、triage、dispatcher、chat）で、どのプロセスを動かすかを決める。

5つのアプリは同じイメージを使う。Container App の定義で command を上書きしない（最初の provision で
仮のイメージを載せても、定義が壊れないようにする）。
"""

from __future__ import annotations

import importlib
import os

ROLES = {
    "worker": "proactive_agent.worker",
    "ingest": "proactive_agent.ingest_app",
    "triage": "proactive_agent.triage_worker",
    "dispatcher": "proactive_agent.dispatcher",
    "chat": "proactive_agent.chat_app.server",
}


def main() -> None:
    role = os.environ.get("PROACTIVE_ROLE", "worker")
    if role not in ROLES:
        raise SystemExit(f"PROACTIVE_ROLE={role!r} は未対応（{', '.join(ROLES)}）")
    importlib.import_module(ROLES[role]).main()


if __name__ == "__main__":
    main()

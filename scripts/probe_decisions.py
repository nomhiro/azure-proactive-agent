"""Decisions API を、雛形のイベントで呼んで、返った確率を表示する（Triage の動作確認用）。

自分の Entra ID（az login）で呼ぶ。Triage の Managed Identity が通ることの確認は、デプロイした
triage の判断ログで行う（docs/design.md 15章）。

使い方: uv run python scripts/probe_decisions.py [--sample untriaged-bug] [--repeat 3]
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import UTC, datetime

from azure.identity import DefaultAzureCredential

from proactive_agent.config import decisions_endpoint, load_azd_env
from proactive_agent.console.samples import BY_KEY, SAMPLES
from proactive_agent.decisions_client import DecisionsClient
from proactive_agent.gateway import GatewayEvent, summarize

CHARTER = "目的: 2027年3月末までに決済画面を新しい API に移行する。リーダー: 佐藤。"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sample", action="append", choices=sorted(BY_KEY))
    parser.add_argument("--repeat", type=int, default=1)
    args = parser.parse_args()

    load_azd_env()
    client = DecisionsClient(
        decisions_endpoint(),
        os.environ["AZURE_FOUNDRY_MODEL_DEPLOYMENT_NAME"],
        DefaultAzureCredential(),
    )
    keys = args.sample or [s.key for s in SAMPLES if s.expected == "モデルが判断"]
    for key in keys:
        sample = BY_KEY[key]
        payload = sample.build(sample.repo)
        action = payload.get("action")
        event = GatewayEvent(
            source="github",
            id=f"probe-{key}",
            type=f"com.github.{sample.event_name}" + (f".{action}" if action else ""),
            time=datetime.now(UTC),
            data=payload,
        )
        for i in range(args.repeat):
            verdict = client.decide(summarize(event), CHARTER)
            print(json.dumps({"sample": key, "try": i + 1, **verdict.__dict__}, ensure_ascii=False))


if __name__ == "__main__":
    main()

"""模擬の職場の 1 日の合否を、エンジンのログ、隠しラベル、チャットから判定する。

設計書 21.13 の単位 1。

(2)、(2b)、(3)、(4)、(5) を判定し、(1)、(6)、(7) は「ここでは確かめない」と表示する。
合否の決め方と、(5) の勘所メモの形は `proactive_agent/sim/check.py` の冒頭にある。
LLM の振る舞いに依る項目は 1 回では決まらないので、文面の種を変えて 3 日流し、3 日とも
通ることを見る。

使い方: uv run python scripts/sim_check.py --run-id s1-20270118
環境変数は `proactive_agent/sim/settings.py`（模擬のアカウントを読むので、模擬の job の ID か、
そのロールを持つ人で実行する）。FAIL があれば終了コード 1。
"""

from __future__ import annotations

import argparse
import sys

from azure.cosmos import CosmosClient
from azure.identity import DefaultAzureCredential

from proactive_agent.sim.check import collect, evaluate, format_report, passed
from proactive_agent.sim.cosmos import HIDDEN, LOG, WORLD, CosmosHidden, CosmosLog, CosmosWorld
from proactive_agent.sim.http import HttpSimChat
from proactive_agent.sim.settings import SimSettings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--run-id", required=True, help="例 s1-20270118")
    args = parser.parse_args()

    settings = SimSettings.from_env()
    credential = DefaultAzureCredential()
    database = CosmosClient(settings.cosmos_endpoint, credential).get_database_client(
        settings.cosmos_database
    )
    data = collect(
        args.run_id,
        CosmosWorld(database.get_container_client(WORLD)),
        CosmosHidden(database.get_container_client(HIDDEN)),
        CosmosLog(database.get_container_client(LOG)),
        HttpSimChat(settings.chat_url, settings.chat_audience, credential),
        settings.project_id,
    )
    results = evaluate(data)
    sys.stdout.reconfigure(encoding="utf-8")
    print(format_report(args.run_id, results))
    return 0 if passed(results) else 1


if __name__ == "__main__":
    sys.exit(main())

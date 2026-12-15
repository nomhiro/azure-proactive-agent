"""模擬の job の入口（設計書 21.5 のイベント駆動の job）。

  python -m proactive_agent.sim seed --date 2027-01-18
      1 日分を置き、最初の起こす時刻を予約する
  python -m proactive_agent.sim run-due [--run-id ID]
      起こされた時刻までの出来事を処理し、次を予約する

`run-due` は、`--run-id` がなければ `sim` キューの予約を 1 件受け取り、本文の run id を使う。処理が
終わってからメッセージを完了にする。時計は差し込める（既定は現在時刻）。エンジンは何度走っても冪等。
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime

from proactive_agent.sim.engine import Engine, seed_run
from proactive_agent.sim.ports import (
    ConcreteQuestionJudge,
    HiddenStore,
    LogStore,
    PersonaWriter,
    SimChat,
    WakeQueue,
    WorkplaceIngest,
    WorldStore,
)
from proactive_agent.sim.scenario import build_s1, scenario_for_run
from proactive_agent.sim.settings import SimSettings

log = logging.getLogger(__name__)


@dataclass
class Wiring:
    world: WorldStore
    hidden: HiddenStore
    log: LogStore
    ingest: WorkplaceIngest
    chat: SimChat
    writer: PersonaWriter
    judge: ConcreteQuestionJudge
    wakes: WakeQueue
    token_report: Callable[[], str] = lambda: ""


def wire_from_env(settings: SimSettings) -> Wiring:
    """本物をつなぐ。Azure に出る（このモジュールの外のテストでは呼ばない）。"""
    from azure.cosmos import CosmosClient
    from azure.identity import DefaultAzureCredential
    from azure.servicebus import ServiceBusClient

    from proactive_agent.sim.cosmos import HIDDEN, LOG, WORLD, CosmosHidden, CosmosLog, CosmosWorld
    from proactive_agent.sim.http import HttpSimChat, HttpWorkplaceIngest
    from proactive_agent.sim.llm import AzurePersonaWriter, AzureQuestionJudge, ChatDeployment
    from proactive_agent.sim.wakes import ServiceBusWakeQueue

    credential = DefaultAzureCredential()  # Container Apps では AZURE_CLIENT_ID の Managed Identity
    database = CosmosClient(settings.cosmos_endpoint, credential).get_database_client(
        settings.cosmos_database
    )
    persona = ChatDeployment(settings.openai_endpoint, settings.persona_deployment, credential)
    judge = (
        persona
        if settings.judge_deployment == settings.persona_deployment
        else ChatDeployment(settings.openai_endpoint, settings.judge_deployment, credential)
    )
    deployments = {id(persona): persona, id(judge): judge}.values()

    def token_report() -> str:
        calls = sum(d.usage.calls for d in deployments)
        prompt = sum(d.usage.prompt_tokens for d in deployments)
        completion = sum(d.usage.completion_tokens for d in deployments)
        return f"モデルの呼び出し {calls} 回、入力 {prompt} トークン、出力 {completion} トークン"

    return Wiring(
        world=CosmosWorld(database.get_container_client(WORLD)),
        hidden=CosmosHidden(database.get_container_client(HIDDEN)),
        log=CosmosLog(database.get_container_client(LOG)),
        ingest=HttpWorkplaceIngest(settings.ingest_url, settings.ingest_audience, credential),
        chat=HttpSimChat(settings.chat_url, settings.chat_audience, credential),
        writer=AzurePersonaWriter(persona),
        judge=AzureQuestionJudge(judge),
        wakes=ServiceBusWakeQueue(
            ServiceBusClient(settings.servicebus_fqdn, credential), settings.wake_queue
        ),
        token_report=token_report,
    )


def _now() -> datetime:
    return datetime.now(UTC)


def run_seed(day: date, settings: SimSettings, wiring: Wiring) -> str:
    scenario = build_s1(day)
    first = seed_run(scenario, wiring.world, wiring.hidden, wiring.wakes, settings.hours)
    return f"{scenario.run_id} を置いた。最初の起こす時刻 {first}"


def run_due(
    run_id: str | None, settings: SimSettings, wiring: Wiring, clock: Callable[[], datetime]
) -> str:
    lease = None
    if run_id is None:
        lease = wiring.wakes.receive()
        if lease is None:
            return "起こす予約がない。何もしない"
        run_id = lease.run_id
    scenario = scenario_for_run(run_id)
    engine = Engine(
        scenario,
        project_id=settings.project_id,
        workplace_id=settings.workplace_id,
        world=wiring.world,
        hidden=wiring.hidden,
        log=wiring.log,
        ingest=wiring.ingest,
        chat=wiring.chat,
        writer=wiring.writer,
        judge=wiring.judge,
        wakes=wiring.wakes,
        hours=settings.hours,
    )
    summary = engine.run_due(clock())
    if lease is not None:
        lease.complete()
    return (
        f"{run_id}: 出来事 {len(summary.emitted)} 件、返事 {len(summary.replies)} 件、"
        f"次の予約 {summary.next_wake}。{wiring.token_report()}"
    )


def main(
    argv: list[str] | None = None,
    *,
    env: Mapping[str, str] = os.environ,
    clock: Callable[[], datetime] = _now,
    wire: Callable[[SimSettings], Wiring] = wire_from_env,
) -> int:
    parser = argparse.ArgumentParser(prog="python -m proactive_agent.sim")
    sub = parser.add_subparsers(dest="command", required=True)
    seed = sub.add_parser("seed", help="1 日分を置いて、最初の起こす時刻を予約する")
    seed.add_argument("--date", required=True, type=date.fromisoformat, help="YYYY-MM-DD（平日）")
    run = sub.add_parser("run-due", help="起こされた時刻までを処理して、次を予約する")
    run.add_argument("--run-id", help="なければ sim キューの予約から取る")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = SimSettings.from_env(env)
    wiring = wire(settings)
    if args.command == "seed":
        message = run_seed(args.date, settings, wiring)
    else:
        message = run_due(args.run_id, settings, wiring, clock)
    print(message)
    return 0


if __name__ == "__main__":
    sys.exit(main())

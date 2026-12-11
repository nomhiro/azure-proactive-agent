"""config/schedules.yaml を Timer ストアに反映する（冪等）。設計書 16章。

  sync   schedule を作り、cron やタイムゾーンが変わったもの、arm が失われたものは arm し直し、
         config から消えたものは cancelled にする。何度実行しても同じ状態になる
  list   Timer ストアの内容と、inbox に予約されているメッセージを表示する（arm の確認）

自分の Entra ID（az login）で Cosmos DB と Service Bus に入る。worker が同時に動いていてもよい
（書き込みは etag で守られ、ぶつかったら読み直す）。

使い方: uv run python scripts/timers_sync.py sync [--config-dir config]
"""

from __future__ import annotations

import argparse
from pathlib import Path

from azure.identity import DefaultAzureCredential
from azure.servicebus import ServiceBusClient

from proactive_agent.config import (
    INBOX_QUEUE,
    CosmosSettings,
    Settings,
    configure_logging,
    load_azd_env,
)
from proactive_agent.inbox_scheduler import ServiceBusInboxScheduler
from proactive_agent.schedules import load_schedules
from proactive_agent.store import Containers
from proactive_agent.timer_service import TimerService


def peek_scheduled(client: ServiceBusClient, project_id: str) -> list[tuple[str, str]]:
    """inbox に予約されているメッセージ（message_id、予定時刻）。peek なのでロックは取らない。

    session つきのキューの peek は session を開く。worker が同じ session を持っていると待たされる。
    """
    with client.get_queue_receiver(INBOX_QUEUE, session_id=project_id, max_wait_time=5) as r:
        return [
            (str(m.message_id), f"{m.scheduled_enqueue_time_utc:%Y-%m-%d %H:%M:%S}")
            for m in r.peek_messages(max_message_count=50)
            if m.scheduled_enqueue_time_utc
        ]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["sync", "list"])
    parser.add_argument("--config-dir", type=Path, default=Path("config"))
    args = parser.parse_args()

    configure_logging()
    load_azd_env()
    credential = DefaultAzureCredential()
    containers = Containers(CosmosSettings.from_env(), credential)
    with ServiceBusClient(Settings.from_env().servicebus_fqdn, credential) as client:
        if args.command == "sync":
            service = TimerService(containers.timers, ServiceBusInboxScheduler(client))
            for line in service.sync(load_schedules(args.config_dir).specs):
                print(line)
            return
        timers = containers.timers.all()
        for t in sorted(timers, key=lambda t: (t.project_id, t.id)):
            print(
                f"{t.project_id}/{t.id} {t.kind} {t.status} armed_due={t.armed_due_at} "
                f"token={t.armed_token} seq={t.armed_sequence_number} fired_due={t.fired_due_at} "
                f"completed={t.completed_token}"
            )
        for project_id in sorted({t.project_id for t in timers}):
            for message_id, due in peek_scheduled(client, project_id):
                print(f"  予約 {project_id} {due} UTC {message_id}")


if __name__ == "__main__":
    main()

"""チャットアプリの起動（PROACTIVE_ROLE=chat）。

プロジェクトの一覧は、worker が読む config/ の担当割り当て（assignments.yaml）と周期の仕事
（schedules.yaml）にあるものにする。tenant_id もここから決める。
"""

from __future__ import annotations

import logging

import uvicorn
from azure.identity import DefaultAzureCredential
from azure.servicebus import ServiceBusClient

from proactive_agent.chat_app.app import ChatService, create_app
from proactive_agent.config import ChatSettings, configure_logging
from proactive_agent.inbox_scheduler import ServiceBusInboxSender
from proactive_agent.registry import config_dir_from_env, load_config
from proactive_agent.schedules import load_schedules
from proactive_agent.store import Containers

log = logging.getLogger(__name__)


def known_projects() -> dict[str, str]:
    """project_id -> tenant_id。担当割り当てと周期の仕事にあるプロジェクト。"""
    directory = config_dir_from_env()
    projects = {a.project_id: a.tenant_id for a in load_config(directory).assignments}
    projects.update(load_schedules(directory).tenants)
    return projects


def main() -> None:
    configure_logging()
    settings = ChatSettings.from_env()
    credential = DefaultAzureCredential()  # Container Apps では AZURE_CLIENT_ID の Managed Identity
    projects = known_projects()
    containers = Containers(settings.cosmos, credential)
    service = ChatService(
        containers.chat,
        containers.outbox,  # 承認待ち（Suspension）を読む。書かない
        ServiceBusInboxSender(ServiceBusClient(settings.servicebus_fqdn, credential)),
        projects,
    )
    log.info("chat 開始 port=%d projects=%s", settings.port, sorted(projects))
    uvicorn.run(create_app(service), host="0.0.0.0", port=settings.port, log_config=None)


if __name__ == "__main__":
    main()

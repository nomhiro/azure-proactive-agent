"""メンバー表（Cosmos DB の `members`、/project_id）。誰がどのロールを持つかの正本（設計書 18章）。

書くのは管理者の script（scripts/members.py）だけで、worker は承認の関所で読むだけにする。
"""

from __future__ import annotations

from datetime import datetime

from azure.cosmos import ContainerProxy
from azure.cosmos.exceptions import CosmosResourceNotFoundError

from proactive_agent.approvals import Member, Role

MEMBERS = "members"


class CosmosMemberStore:
    def __init__(self, container: ContainerProxy) -> None:
        self._container = container

    def get(self, project_id: str, member_id: str) -> Member | None:
        try:
            return Member.model_validate(
                self._container.read_item(member_id, partition_key=project_id)
            )
        except CosmosResourceNotFoundError:
            return None

    def put(
        self, project_id: str, member_id: str, name: str, roles: list[Role], at: datetime
    ) -> Member:
        member = Member(id=member_id, project_id=project_id, name=name, roles=roles, updated_at=at)
        self._container.upsert_item(member.model_dump(mode="json"))
        return member

    def remove(self, project_id: str, member_id: str) -> bool:
        try:
            self._container.delete_item(member_id, partition_key=project_id)
        except CosmosResourceNotFoundError:
            return False
        return True

    def list(self, project_id: str) -> list[Member]:
        items = self._container.query_items(
            "SELECT * FROM c WHERE c.project_id = @project ORDER BY c.name",
            parameters=[{"name": "@project", "value": project_id}],
            partition_key=project_id,
        )
        return [Member.model_validate(i) for i in items]

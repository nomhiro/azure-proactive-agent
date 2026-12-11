"""Cosmos DB（データベース agent）の3つのコンテナー。

| コンテナー | パーティションキー | 書く人 |
|---|---|---|
| decisions | /event_key | Triage（判断ログ。重複として捨てたものも含む） |
| pending | /project_id | Triage（record の保留イベント。M3 の brief が読む） |
| runs | /project_id | worker（run の記録） |

認証は Entra ID のみ（ローカル認証は無効）。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Literal

from azure.core.credentials import TokenCredential
from azure.cosmos import ContainerProxy, CosmosClient
from azure.cosmos.exceptions import CosmosResourceExistsError, CosmosResourceNotFoundError
from pydantic import BaseModel, ConfigDict

from proactive_agent.config import CosmosSettings
from proactive_agent.triage import PendingEvent, TriageDecision

DECISIONS = "decisions"
PENDING = "pending"
RUNS = "runs"


class RunRecord(BaseModel):
    """1回の run の記録。id は run_id（束から決まる）なので、再試行は同じ文書を更新する。"""

    model_config = ConfigDict(extra="ignore")

    id: str
    project_id: str
    tenant_id: str
    event_ids: list[str]
    event_keys: list[str]
    status: Literal["started", "completed", "failed"]
    started_at: datetime
    finished_at: datetime | None = None
    round_trips: int | None = None
    tool_names: list[str] = []
    error: str | None = None


def _dump(model: BaseModel) -> dict[str, Any]:
    return model.model_dump(mode="json")


class CosmosDecisionStore:
    def __init__(self, container: ContainerProxy) -> None:
        self._container = container

    def get(self, event_key: str, decision_id: str) -> TriageDecision | None:
        try:
            item = self._container.read_item(decision_id, partition_key=event_key)
        except CosmosResourceNotFoundError:
            return None
        return TriageDecision.model_validate(item)

    def create(self, decision: TriageDecision) -> bool:
        try:
            self._container.create_item(_dump(decision))
        except CosmosResourceExistsError:
            return False
        return True

    def replace(self, decision: TriageDecision) -> None:
        self._container.upsert_item(_dump(decision))

    def recent(self, limit: int) -> list[TriageDecision]:
        items = self._container.query_items(
            "SELECT * FROM c ORDER BY c.decided_at DESC OFFSET 0 LIMIT @limit",
            parameters=[{"name": "@limit", "value": limit}],
            enable_cross_partition_query=True,
        )
        return [TriageDecision.model_validate(i) for i in items]

    def for_event(self, event_key: str) -> list[TriageDecision]:
        items = self._container.query_items(
            "SELECT * FROM c WHERE c.event_key = @key ORDER BY c.decided_at",
            parameters=[{"name": "@key", "value": event_key}],
            partition_key=event_key,
        )
        return [TriageDecision.model_validate(i) for i in items]


class CosmosPendingStore:
    def __init__(self, container: ContainerProxy) -> None:
        self._container = container

    def upsert(self, item: PendingEvent) -> None:
        self._container.upsert_item(_dump(item))


class CosmosRunStore:
    def __init__(self, container: ContainerProxy) -> None:
        self._container = container

    def record(self, run: RunRecord) -> None:
        self._container.upsert_item(_dump(run))

    def for_event_keys(self, event_keys: Sequence[str]) -> list[RunRecord]:
        items = self._container.query_items(
            "SELECT * FROM c WHERE EXISTS "
            "(SELECT VALUE k FROM k IN c.event_keys WHERE ARRAY_CONTAINS(@keys, k))",
            parameters=[{"name": "@keys", "value": list(event_keys)}],
            enable_cross_partition_query=True,
        )
        return [RunRecord.model_validate(i) for i in items]


class Containers:
    """settings の Cosmos DB アカウントにつなぐ。コンテナーは Bicep が作る（インフラの管轄）。"""

    def __init__(self, settings: CosmosSettings, credential: TokenCredential) -> None:
        database = CosmosClient(settings.endpoint, credential).get_database_client(
            settings.database
        )
        self.decisions = CosmosDecisionStore(database.get_container_client(DECISIONS))
        self.pending = CosmosPendingStore(database.get_container_client(PENDING))
        self.runs = CosmosRunStore(database.get_container_client(RUNS))

"""イベントの控え（Cosmos DB の `event_archive`、/event_key、TTL 90 日。設計書 19章）。

判断ログにはイベントの本文（data）がない。影の評価は、過去の判断を新しいルールで再生するので、
本文を別に残す。担当のあるイベントだけを、Triage が判断の前に「なければ」書く。
本文の上限は Gateway の 200,000 バイトで、Cosmos DB の項目の上限（2 MB）より十分小さい。
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from azure.cosmos import ContainerProxy
from azure.cosmos.exceptions import CosmosResourceExistsError, CosmosResourceNotFoundError
from pydantic import BaseModel, ConfigDict

from proactive_agent.gateway import GatewayEvent

EVENT_ARCHIVE = "event_archive"
# コンテナーの defaultTtl（infra/resources.bicep）と合わせる。90 日
ARCHIVE_TTL_SECONDS = 90 * 24 * 60 * 60


class ArchivedEvent(BaseModel):
    model_config = ConfigDict(extra="ignore")  # Cosmos DB が足す _ts や _etag は読み捨てる

    id: str  # event_key
    event_key: str
    event: GatewayEvent
    archived_at: datetime


class CosmosEventArchive:
    def __init__(self, container: ContainerProxy) -> None:
        self._container = container

    def add(self, event: GatewayEvent, at: datetime) -> None:
        """なければ書く。再配信や、複数のプロジェクトが担当するイベントで、すでにあってよい。"""
        item = ArchivedEvent(
            id=event.event_key, event_key=event.event_key, event=event, archived_at=at
        )
        try:
            self._container.create_item(item.model_dump(mode="json"))
        except CosmosResourceExistsError:
            pass

    def get(self, event_key: str) -> GatewayEvent | None:
        try:
            item = self._container.read_item(event_key, partition_key=event_key)
        except CosmosResourceNotFoundError:
            return None
        return ArchivedEvent.model_validate(item).event

    def get_many(self, event_keys: Iterable[str]) -> dict[str, GatewayEvent]:
        """本文が残っているものだけ。TTL で消えたもの、M6 より前のものは含まれない。"""
        found: dict[str, GatewayEvent] = {}
        for key in sorted(set(event_keys)):
            event = self.get(key)
            if event is not None:
                found[key] = event
        return found

"""業務システムの記録の写し（Cosmos DB の `workplace`、/workplace。設計書 21.16 の 4）。

模擬の職場は、記録の全文を CloudEvent（`com.contoso.workplace.<種類>.<動作>`）に入れて ingest に
送る。Triage は、判断より前に、記録を主の Cosmos DB に upsert する。エージェントの読む道具は、
この写しを読む。文書の id は記録の id で、職場の中で一意にする（種類が違っても同じ id は使わない）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from azure.core import MatchConditions
from azure.cosmos import ContainerProxy
from azure.cosmos.exceptions import (
    CosmosAccessConditionFailedError,
    CosmosResourceExistsError,
    CosmosResourceNotFoundError,
)
from pydantic import BaseModel, ConfigDict

from proactive_agent.gateway import WORKPLACE_SOURCE, GatewayEvent, WorkplaceData

WORKPLACE = "workplace"
_TYPE_PREFIX = "com.contoso.workplace."
# 他のレプリカと続けてぶつかったときの上限。超えたら例外にして、メッセージの再配信に任せる
MAX_UPSERT_ATTEMPTS = 5


class WorkplaceRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")  # Cosmos DB が足す _ts や _etag は読み捨てる

    id: str  # 記録の id
    workplace: str  # パーティションキー
    kind: str  # type の <種類>（trouble、doc、past_case など）
    record: dict[str, Any]  # 記録の全文（最後に反映したイベントのもの）
    event_key: str
    event_time: datetime

    def supersedes(self, stored: WorkplaceRecord | None) -> bool:
        """保存済みの写しを、これで置き換えてよいか。より新しいイベントの写しは、古い再配信で戻さない。"""
        return stored is None or stored.event_time <= self.event_time


def record_from_event(event: GatewayEvent) -> WorkplaceRecord:
    """送り元 workplace のイベントから写しを作る。形は ingest が検査済み（同じモデルで読む）。"""
    if event.source != WORKPLACE_SOURCE:
        raise ValueError(f"送り元 {event.source} は workplace ではない")
    data = WorkplaceData.model_validate(event.data)
    kind = event.type.removeprefix(_TYPE_PREFIX).split(".")[0]
    return WorkplaceRecord(
        id=data.record["id"],
        workplace=data.workplace,
        kind=kind,
        record=data.record,
        event_key=event.event_key,
        event_time=event.time,
    )


class CosmosWorkplaceStore:
    def __init__(self, container: ContainerProxy) -> None:
        self._container = container

    def get(self, workplace: str, record_id: str) -> WorkplaceRecord | None:
        return self._read(workplace, record_id)[0]

    def _read(self, workplace: str, record_id: str) -> tuple[WorkplaceRecord | None, str | None]:
        try:
            item = self._container.read_item(record_id, partition_key=workplace)
        except CosmosResourceNotFoundError:
            return None, None
        return WorkplaceRecord.model_validate(item), item["_etag"]

    def list_kind(self, workplace: str, kind: str, limit: int) -> list[WorkplaceRecord]:
        """職場の、ある種類の記録を、写したイベントの新しい順に limit 件まで（読む道具が使う）。"""
        items = self._container.query_items(
            "SELECT * FROM c WHERE c.kind = @kind ORDER BY c.event_time DESC OFFSET 0 LIMIT @limit",
            parameters=[
                {"name": "@kind", "value": kind},
                {"name": "@limit", "value": limit},
            ],
            partition_key=workplace,
        )
        return [WorkplaceRecord.model_validate(i) for i in items]

    def upsert(self, record: WorkplaceRecord) -> bool:
        """置き換えたら True。保存済みのほうが新しければ何もしない。

        Triage は複数のレプリカで動く。読んだあとに別のレプリカが同じ記録を書いたら、読み直して
        新しさを比べ直す（`_etag` の条件つきで書く。collapse.py と同じ）。
        同じイベントを何度書いても、結果は同じ。
        """
        body = record.model_dump(mode="json")
        for _ in range(MAX_UPSERT_ATTEMPTS):
            stored, etag = self._read(record.workplace, record.id)
            if not record.supersedes(stored):
                return False
            try:
                if stored is None:
                    self._container.create_item(body)
                else:
                    self._container.replace_item(
                        record.id, body, etag=etag, match_condition=MatchConditions.IfNotModified
                    )
            except (
                CosmosResourceExistsError,
                CosmosAccessConditionFailedError,
                CosmosResourceNotFoundError,
            ):
                continue  # 読んだあとに別のレプリカが書いた（または消えた）。読み直す
            return True
        raise RuntimeError(
            f"記録 {record.workplace}/{record.id} を {MAX_UPSERT_ATTEMPTS} 回続けて書けない"
        )

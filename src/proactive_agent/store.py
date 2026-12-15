"""Cosmos DB（データベース agent）の3つのコンテナー。

| コンテナー | パーティションキー | 書く人 |
|---|---|---|
| decisions | /event_key | Triage（判断ログ。重複として捨てたものも含む） |
| pending | /project_id | Triage（record の保留イベント）。worker の brief が読んで既読にする |
| runs | /project_id | worker（run の記録） |
| timers | /project_id | worker（フォローアップ、起きた回の記録）、`timers sync`（schedule） |
| outbox | /project_id | worker（行と受領証）、dispatcher（配信の状態）。outbox.py |
| chat | /project_id | dispatcher のチャットアダプター、チャットアプリ。chat.py |
| members | /project_id | 管理者の script（scripts/members.py）。worker が承認の関所で読む |
| github_sim | /repo | worker（承認した GitHub への書き込みの模擬。M5）。github_sim.py |
| rulesets | /project_id | scripts/rules.py（M6）。Triage が読み、collapse.py も書く |
| event_archive | /event_key | Triage（担当のあるイベントの本文。M6、TTL 90 日）。影の評価が読む |
| workplace | /workplace | Triage（模擬の職場の記録の写し。M8、21.16）。workplace.py |

認証は Entra ID のみ（ローカル認証は無効）。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from azure.core import MatchConditions
from azure.core.credentials import TokenCredential
from azure.cosmos import ContainerProxy, CosmosClient
from azure.cosmos.exceptions import (
    CosmosAccessConditionFailedError,
    CosmosResourceExistsError,
    CosmosResourceNotFoundError,
)
from pydantic import BaseModel, ConfigDict

from proactive_agent.archive import EVENT_ARCHIVE, CosmosEventArchive
from proactive_agent.chat import CHAT, CosmosChatStore
from proactive_agent.collapse import CosmosCollapseStore
from proactive_agent.config import CosmosSettings
from proactive_agent.github_sim import GITHUB_SIM, CosmosSimulatedGitHub
from proactive_agent.members import MEMBERS, CosmosMemberStore
from proactive_agent.outbox import OUTBOX, CosmosOutboxStore
from proactive_agent.rulestore import RULESETS, CosmosRuleStore
from proactive_agent.timers import Timer, TimerConflict, TimerKind
from proactive_agent.triage import PendingEvent, TriageDecision
from proactive_agent.workplace import WORKPLACE, CosmosWorkplaceStore

DECISIONS = "decisions"
PENDING = "pending"
RUNS = "runs"
TIMERS = "timers"


class RunRecord(BaseModel):
    """1回の run の記録。id は run_id（束から決まる）なので、再試行は同じ文書を更新する。"""

    model_config = ConfigDict(extra="ignore")

    id: str
    project_id: str
    tenant_id: str
    event_ids: list[str]
    event_keys: list[str]
    # suspended は、承認待ちで止まった run。成功の一種（投稿、受領証、承認待ちは書いてある）
    status: Literal["started", "completed", "failed", "suspended"]
    started_at: datetime
    finished_at: datetime | None = None
    round_trips: int | None = None
    tool_names: list[str] = []
    error: str | None = None
    # エージェントの最後の応答。チャットに出たものとは別に、診断のために残す。
    final_text: str | None = None
    # この run のプロンプトに入れた保留イベント（brief だけ）。二度渡していないことの証拠。
    pending_event_ids: list[str] = []
    # この run が outbox に書いたメッセージの ID（0件のこともある）
    outbox_ids: list[str] = []


def _dump(model: BaseModel) -> dict[str, Any]:
    return model.model_dump(mode="json")


@dataclass(frozen=True)
class DecisionQuery:
    """判断ログの問い合わせの結果と、かかった費用（ページごとの x-ms-request-charge の合計）。"""

    items: list[TriageDecision]
    request_charge: float
    pages: int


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

    def for_project_since(self, project_id: str, since: datetime) -> DecisionQuery:
        """プロジェクトの、since 以降の判断。/event_key のコンテナーなので、パーティションをまたぐ。

        重複（dedupe）は除く。ページごとの費用を足す（最後のページの値だけでは足りない）。
        """
        pager = self._container.query_items(
            "SELECT * FROM c WHERE c.project_id = @project AND c.decided_at >= @since "
            "AND c.decided_by != 'dedupe'",
            parameters=[
                {"name": "@project", "value": project_id},
                {"name": "@since", "value": since.isoformat()},
            ],
            enable_cross_partition_query=True,
        ).by_page()
        items: list[TriageDecision] = []
        charge = 0.0
        pages = 0
        for page in pager:
            items.extend(TriageDecision.model_validate(i) for i in page)
            headers = self._container.client_connection.last_response_headers
            charge += float(headers.get("x-ms-request-charge", 0))
            pages += 1
        return DecisionQuery(items, charge, pages)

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

    def add(self, item: PendingEvent) -> None:
        """なければ書く。すでにあれば何もしない（Triage の再配信が、既読の印を消さないように）。"""
        try:
            self._container.create_item(_dump(item))
        except CosmosResourceExistsError:
            pass

    def unread_for_brief(
        self, project_id: str, brief_event_id: str, limit: int
    ) -> list[PendingEvent]:
        """未読か、同じ brief（timer の event_id）がすでに既読にしたもの。やり直しで同じ集合になる。

        M2 までに書かれた文書には read_by がないので、未定義も未読として数える。
        """
        items = self._container.query_items(
            "SELECT * FROM c WHERE c.project_id = @project AND "
            "(NOT IS_DEFINED(c.read_by) OR IS_NULL(c.read_by) OR c.read_by = @brief) "
            "ORDER BY c.received_at OFFSET 0 LIMIT @limit",
            parameters=[
                {"name": "@project", "value": project_id},
                {"name": "@brief", "value": brief_event_id},
                {"name": "@limit", "value": limit},
            ],
            partition_key=project_id,
        )
        return [PendingEvent.model_validate(i) for i in items]

    def mark_read(self, items: Sequence[PendingEvent], brief_event_id: str, at: datetime) -> None:
        """既読にする。patch なので他の項目に触れず、同じ印を何度付けてもよい。"""
        for item in items:
            self._container.patch_item(
                item.id,
                partition_key=item.project_id,
                patch_operations=[
                    {"op": "set", "path": "/read_by", "value": brief_event_id},
                    {"op": "set", "path": "/read_at", "value": at.isoformat()},
                ],
            )

    def get(self, project_id: str, item_id: str) -> PendingEvent | None:
        try:
            return PendingEvent.model_validate(
                self._container.read_item(item_id, partition_key=project_id)
            )
        except CosmosResourceNotFoundError:
            return None


class CosmosRunStore:
    def __init__(self, container: ContainerProxy) -> None:
        self._container = container

    def record(self, run: RunRecord) -> None:
        self._container.upsert_item(_dump(run))

    def recent(self, limit: int) -> list[RunRecord]:
        items = self._container.query_items(
            "SELECT * FROM c ORDER BY c.started_at DESC OFFSET 0 LIMIT @limit",
            parameters=[{"name": "@limit", "value": limit}],
            enable_cross_partition_query=True,
        )
        return [RunRecord.model_validate(i) for i in items]

    def for_event_id_prefix(self, project_id: str, prefix: str) -> list[RunRecord]:
        """event_id が prefix で始まるイベントを含む run（タイマーの回は `timer_id:` で始まる）。"""
        items = self._container.query_items(
            "SELECT * FROM c WHERE c.project_id = @project AND EXISTS "
            "(SELECT VALUE e FROM e IN c.event_ids WHERE STARTSWITH(e, @prefix)) "
            "ORDER BY c.started_at",
            parameters=[
                {"name": "@project", "value": project_id},
                {"name": "@prefix", "value": prefix},
            ],
            partition_key=project_id,
        )
        return [RunRecord.model_validate(i) for i in items]

    def for_event_keys(self, event_keys: Sequence[str]) -> list[RunRecord]:
        items = self._container.query_items(
            "SELECT * FROM c WHERE EXISTS "
            "(SELECT VALUE k FROM k IN c.event_keys WHERE ARRAY_CONTAINS(@keys, k))",
            parameters=[{"name": "@keys", "value": list(event_keys)}],
            enable_cross_partition_query=True,
        )
        return [RunRecord.model_validate(i) for i in items]


class CosmosTimerStore:
    def __init__(self, container: ContainerProxy) -> None:
        self._container = container

    def get(self, project_id: str, timer_id: str) -> Timer | None:
        try:
            return Timer.model_validate(
                self._container.read_item(timer_id, partition_key=project_id)
            )
        except CosmosResourceNotFoundError:
            return None

    def create(self, timer: Timer) -> Timer:
        try:
            return Timer.model_validate(self._container.create_item(_dump(timer)))
        except CosmosResourceExistsError as e:
            raise TimerConflict(f"timer {timer.id} はすでにある") from e

    def replace(self, timer: Timer) -> Timer:
        if timer.etag is None:
            raise ValueError("etag のない Timer は置き換えられない（読んだものを変えて渡す）")
        try:
            replaced = self._container.replace_item(
                timer.id,
                _dump(timer),
                etag=timer.etag,
                match_condition=MatchConditions.IfNotModified,
            )
        except CosmosAccessConditionFailedError as e:
            raise TimerConflict(f"timer {timer.id} が読んだあとに更新された") from e
        return Timer.model_validate(replaced)

    def list_for_project(self, project_id: str, kind: TimerKind) -> list[Timer]:
        items = self._container.query_items(
            "SELECT * FROM c WHERE c.project_id = @project AND c.kind = @kind",
            parameters=[
                {"name": "@project", "value": project_id},
                {"name": "@kind", "value": kind},
            ],
            partition_key=project_id,
        )
        return [Timer.model_validate(i) for i in items]

    def list_config_schedules(self) -> list[Timer]:
        items = self._container.query_items(
            "SELECT * FROM c WHERE c.created_by = 'config'", enable_cross_partition_query=True
        )
        return [Timer.model_validate(i) for i in items]

    def all(self) -> list[Timer]:
        items = self._container.query_items("SELECT * FROM c", enable_cross_partition_query=True)
        return [Timer.model_validate(i) for i in items]


class Containers:
    """settings の Cosmos DB アカウントにつなぐ。コンテナーは Bicep が作る（インフラの管轄）。"""

    def __init__(self, settings: CosmosSettings, credential: TokenCredential) -> None:
        database = CosmosClient(settings.endpoint, credential).get_database_client(
            settings.database
        )
        self.decisions = CosmosDecisionStore(database.get_container_client(DECISIONS))
        self.pending = CosmosPendingStore(database.get_container_client(PENDING))
        self.runs = CosmosRunStore(database.get_container_client(RUNS))
        self.timers = CosmosTimerStore(database.get_container_client(TIMERS))
        self.outbox = CosmosOutboxStore(database.get_container_client(OUTBOX))
        self.chat = CosmosChatStore(database.get_container_client(CHAT))
        self.members = CosmosMemberStore(database.get_container_client(MEMBERS))
        self.github = CosmosSimulatedGitHub(database.get_container_client(GITHUB_SIM))
        self.rules = CosmosRuleStore(database.get_container_client(RULESETS))
        # 同じコンテナー（rulesets）に type=collapse の文書として置く。増設はしない
        self.collapse = CosmosCollapseStore(database.get_container_client(RULESETS))
        self.archive = CosmosEventArchive(database.get_container_client(EVENT_ARCHIVE))
        self.workplace = CosmosWorkplaceStore(database.get_container_client(WORKPLACE))

"""プロジェクトのルールの保存（Cosmos DB の `rulesets`、/project_id。設計書 4.2、19章）。

同じパーティションに、3種類の文書が入る。

| type | id | 内容 |
|---|---|---|
| version | `v-<版>` | ルールの集合の1つの版。作ったら変えない（同じ内容は同じ版になる） |
| active | `active` | 有効な版の印と、有効化と切り戻しの履歴。`_etag` つきで置き換える |
| proposal | `prop-<ハッシュ>` | ルールの変更案（候補のルールの全体）と、影の評価の結果 |

版は消さない。切り戻しは、有効な版の印を前の版に戻すだけである。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Protocol

from azure.core import MatchConditions
from azure.cosmos import ContainerProxy
from azure.cosmos.exceptions import (
    CosmosAccessConditionFailedError,
    CosmosResourceExistsError,
    CosmosResourceNotFoundError,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator

from proactive_agent.rules import TriageRule, rules_version
from proactive_agent.shadow import ShadowReport

RULESETS = "rulesets"

VersionOrigin = Literal["seed", "human", "proposal"]
ProposalOrigin = Literal["human", "aggregation"]
ProposalStatus = Literal["draft", "evaluated", "activated", "rejected"]
ActivationKind = Literal["seed", "activate", "rollback"]
SEED_ACTOR = "seed"


class RuleConflict(Exception):
    """有効な版の印が、読んだあとに別の操作で書き換えられた（etag が合わない）。"""


class RuleVersion(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str  # "v-" + version
    type: Literal["version"] = "version"
    project_id: str
    version: str  # rules の正規化した内容の SHA-256 の先頭12桁
    rules: list[TriageRule]  # layer は project か learned
    parent: str | None = None  # 元にした版
    origin: VersionOrigin
    proposal_id: str | None = None
    created_by: str  # 人の oid（表示するときは mask_actor）か "seed"
    created_at: datetime

    @model_validator(mode="after")
    def _version_matches_content(self) -> RuleVersion:
        if self.version != rules_version(self.rules) or self.id != f"v-{self.version}":
            raise ValueError(f"版 {self.version} が内容（または id）と合わない")
        return self


class Activation(BaseModel):
    """有効な版の印を切り替えた記録。"""

    kind: ActivationKind
    at: datetime
    by: str
    from_version: str | None
    to_version: str
    reason: str
    proposal_id: str | None = None


class ActiveRules(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: Literal["active"] = "active"
    type: Literal["active"] = "active"
    project_id: str
    version: str
    history: list[Activation]
    # 読んだときの _etag（書き戻しの条件）と _ts（最後に書いた時刻。秒）。新しいものは None
    etag: str | None = Field(default=None, validation_alias="_etag", exclude=True)
    written_ts: int | None = Field(default=None, validation_alias="_ts", exclude=True)

    def previous_version(self) -> str | None:
        """切り戻し先の既定。履歴を新しい順にたどって、いまと違う最初の版。"""
        for entry in reversed(self.history):
            if entry.from_version and entry.from_version != self.version:
                return entry.from_version
        return None


class Evidence(BaseModel):
    """集計の案の根拠。決まった計算の入力と結果だけで、説明文は持たない。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    event_type: str
    decision: Literal["wake", "record", "ignore"]
    count: int  # 数えた判断（モデルが本当にその判断を選び、しきい値以上のもの）
    mean_probability: float  # 選んだ判断の確率の平均
    excluded: int  # 同じ種類で、数えなかったモデルの判断（しきい値に倒した、拒否、M6 より前）
    since: datetime
    until: datetime


class Proposal(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str  # "prop-" + (project, base_version, 候補の版) のハッシュ。同じ案は二度作らない
    type: Literal["proposal"] = "proposal"
    project_id: str
    base_version: str | None  # 案を作ったときの有効な版
    candidate_version: str
    rules: list[TriageRule]  # 候補の全体（base のルール ＋ 足すもの − 外すもの）
    origin: ProposalOrigin
    evidence: list[Evidence] = []
    shadow: ShadowReport | None = None
    status: ProposalStatus = "draft"
    created_by: str
    created_at: datetime


class RuleStore(Protocol):
    def get_active(self, project_id: str) -> ActiveRules | None: ...

    def create_active(self, active: ActiveRules) -> ActiveRules:
        """有効な印がまだないときだけ作る。あれば RuleConflict。"""
        ...

    def replace_active(self, active: ActiveRules) -> ActiveRules:
        """読んだ etag が合うときだけ置き換える。合わなければ RuleConflict。"""
        ...

    def get_version(self, project_id: str, version: str) -> RuleVersion | None: ...

    def put_version(self, version: RuleVersion) -> RuleVersion:
        """なければ作る。同じ版があれば、そちらを返す（版は変えない）。"""
        ...

    def get_proposal(self, project_id: str, proposal_id: str) -> Proposal | None: ...

    def put_proposal(self, proposal: Proposal) -> None: ...

    def list_proposals(self, project_id: str) -> list[Proposal]: ...


def _dump(model: BaseModel) -> dict[str, Any]:
    return model.model_dump(mode="json")


class CosmosRuleStore:
    def __init__(self, container: ContainerProxy) -> None:
        self._container = container

    def get_active(self, project_id: str) -> ActiveRules | None:
        try:
            return ActiveRules.model_validate(
                self._container.read_item("active", partition_key=project_id)
            )
        except CosmosResourceNotFoundError:
            return None

    def create_active(self, active: ActiveRules) -> ActiveRules:
        try:
            return ActiveRules.model_validate(self._container.create_item(_dump(active)))
        except CosmosResourceExistsError as e:
            raise RuleConflict(f"{active.project_id} の有効な版の印がすでにある") from e

    def replace_active(self, active: ActiveRules) -> ActiveRules:
        if active.etag is None:
            raise ValueError("etag のない ActiveRules は置き換えられない（読んだものを変えて渡す）")
        try:
            replaced = self._container.replace_item(
                "active",
                _dump(active),
                etag=active.etag,
                match_condition=MatchConditions.IfNotModified,
            )
        except CosmosAccessConditionFailedError as e:
            raise RuleConflict(f"{active.project_id} の有効な版が読んだあとに書き換えられた") from e
        return ActiveRules.model_validate(replaced)

    def get_version(self, project_id: str, version: str) -> RuleVersion | None:
        try:
            return RuleVersion.model_validate(
                self._container.read_item(f"v-{version}", partition_key=project_id)
            )
        except CosmosResourceNotFoundError:
            return None

    def put_version(self, version: RuleVersion) -> RuleVersion:
        try:
            self._container.create_item(_dump(version))
        except CosmosResourceExistsError:
            existing = self.get_version(version.project_id, version.version)
            if existing is None:
                raise RuntimeError(f"版 {version.version} を作れず、読むこともできない") from None
            return existing
        return version

    def get_proposal(self, project_id: str, proposal_id: str) -> Proposal | None:
        try:
            return Proposal.model_validate(
                self._container.read_item(proposal_id, partition_key=project_id)
            )
        except CosmosResourceNotFoundError:
            return None

    def put_proposal(self, proposal: Proposal) -> None:
        self._container.upsert_item(_dump(proposal))

    def list_proposals(self, project_id: str) -> list[Proposal]:
        items = self._container.query_items(
            "SELECT * FROM c WHERE c.project_id = @project AND c.type = 'proposal' "
            "ORDER BY c.created_at",
            parameters=[{"name": "@project", "value": project_id}],
            partition_key=project_id,
        )
        return [Proposal.model_validate(i) for i in items]

    def list_versions(self, project_id: str) -> list[RuleVersion]:
        items = self._container.query_items(
            "SELECT * FROM c WHERE c.project_id = @project AND c.type = 'version' "
            "ORDER BY c.created_at",
            parameters=[{"name": "@project", "value": project_id}],
            partition_key=project_id,
        )
        return [RuleVersion.model_validate(i) for i in items]

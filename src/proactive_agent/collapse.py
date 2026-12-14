"""wake をまとめる状態の保存（設計書 12.3、20章 B2）。

持つのは「ある key で最後に wake と決めたイベント」だけ。

Cosmos DB の `rulesets`（/project_id）に、key ごとに1文書を置く。type は `collapse`。ルールの版や
案とは type で分かれ、rulestore の問い合わせは type で絞っているので、混ざって読まれない。
書くのは Triage だけで、読み書きとも `_etag` の条件つき（Learn: Transactions and optimistic
concurrency control）。同じ key の文書は、(rule_id, key) から決まる id で1つだけ。増えるのは
イベントの数ではなく、別のワークフローの数なので、消す仕組み（TTL）は置かない。
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Any, Literal

from azure.core import MatchConditions
from azure.cosmos import ContainerProxy
from azure.cosmos.exceptions import (
    CosmosAccessConditionFailedError,
    CosmosResourceExistsError,
    CosmosResourceNotFoundError,
)
from pydantic import BaseModel, ConfigDict, Field

from proactive_agent.rules import LastWake


class CollapseState(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: str
    type: Literal["collapse"] = "collapse"
    project_id: str
    rule_id: str
    key: str
    last_event_key: str
    last_wake_at: datetime
    etag: str | None = Field(default=None, validation_alias="_etag", exclude=True)


def collapse_state_id(rule_id: str, key: str) -> str:
    return "collapse-" + hashlib.sha256(f"{rule_id}\n{key}".encode()).hexdigest()[:32]


class CosmosCollapseStore:
    def __init__(self, container: ContainerProxy) -> None:
        self._container = container

    def get(self, project_id: str, rule_id: str, key: str) -> LastWake | None:
        try:
            item = self._container.read_item(
                collapse_state_id(rule_id, key), partition_key=project_id
            )
        except CosmosResourceNotFoundError:
            return None
        state = CollapseState.model_validate(item)
        return LastWake(state.last_event_key, state.last_wake_at, state.etag)

    def claim(
        self, project_id: str, rule_id: str, key: str, wake: LastWake, seen: LastWake | None
    ) -> bool:
        """読んだ状態（seen）から wake に書き換える。他が先に書いていたら False。

        seen が None なら、なければ作る。あれば（別のイベントが先に作った）False。
        seen があれば、読んだ etag が合うときだけ置き換える。
        """
        if seen is not None and seen.etag is None:
            raise ValueError("etag のない状態は置き換えられない（読んだものを渡す）")
        state = CollapseState(
            id=collapse_state_id(rule_id, key),
            project_id=project_id,
            rule_id=rule_id,
            key=key,
            last_event_key=wake.event_key,
            last_wake_at=wake.at,
        )
        body: dict[str, Any] = state.model_dump(mode="json")
        try:
            if seen is None:
                self._container.create_item(body)
            else:
                self._container.replace_item(
                    state.id, body, etag=seen.etag, match_condition=MatchConditions.IfNotModified
                )
        except (
            CosmosResourceExistsError,
            CosmosAccessConditionFailedError,
            CosmosResourceNotFoundError,
        ):
            return False
        return True

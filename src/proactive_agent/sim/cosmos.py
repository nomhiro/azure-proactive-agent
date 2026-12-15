"""store の Cosmos DB 版。模擬の job だけが読み書きできる、別のアカウントに置く（設計書 21.11）。

主のアカウントの Cosmos DB（worker、Triage、チャットアプリの ID が読める）には、
隠しラベルも隠れた知識も置かない。コンテナーは `world`、`hidden`、`log` の 3 つで、
パーティションキーは `/run_id`。
どの文書も `doc`（種類の札）を持ち、読むときに落とす。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from azure.cosmos import ContainerProxy
from azure.cosmos.exceptions import CosmosResourceNotFoundError

from proactive_agent.sim.model import (
    LOG_ENTRY,
    WORLD_EVENT,
    Knowledge,
    Label,
    LogEntry,
    PersonaState,
    WorldEvent,
)

WORLD = "world"
HIDDEN = "hidden"
LOG = "log"


class _Docs:
    def __init__(self, container: ContainerProxy) -> None:
        self._container = container

    def put(self, doc_id: str, doc: str, body: dict[str, Any]) -> None:
        self._container.upsert_item({**body, "id": doc_id, "doc": doc})

    def get(self, run_id: str, doc_id: str) -> dict[str, Any] | None:
        try:
            return _plain(self._container.read_item(doc_id, partition_key=run_id))
        except CosmosResourceNotFoundError:
            return None

    def all(self, run_id: str, doc: str) -> list[dict[str, Any]]:
        items = self._container.query_items(
            "SELECT * FROM c WHERE c.run_id = @run AND c.doc = @doc ORDER BY c.id",
            parameters=[{"name": "@run", "value": run_id}, {"name": "@doc", "value": doc}],
            partition_key=run_id,
        )
        return [_plain(i) for i in items]


def _plain(item: dict[str, Any]) -> dict[str, Any]:
    """Cosmos DB が足す `_` 始まりの項目と、種類の札を落とす。"""
    return {k: v for k, v in item.items() if not k.startswith("_") and k != "doc"}


class CosmosWorld:
    def __init__(self, container: ContainerProxy) -> None:
        self._docs = _Docs(container)

    def put_events(self, events: Sequence[WorldEvent]) -> None:
        for e in events:
            self._docs.put(e.id, "event", {**e.model_dump(mode="json"), "run_id": e.run_id})

    def events(self, run_id: str) -> list[WorldEvent]:
        events = [WORLD_EVENT.validate_python(d) for d in self._docs.all(run_id, "event")]
        return sorted(events, key=lambda e: (e.due, e.id))

    def get_state(self, run_id: str, persona_id: str) -> PersonaState:
        found = self._docs.get(run_id, f"state:{persona_id}")
        if found is None:
            return PersonaState(run_id=run_id, persona_id=persona_id)
        return PersonaState.model_validate(_drop_id(found))

    def put_state(self, state: PersonaState) -> None:
        self._docs.put(f"state:{state.persona_id}", "state", state.model_dump(mode="json"))


class CosmosHidden:
    def __init__(self, container: ContainerProxy) -> None:
        self._docs = _Docs(container)

    def put_labels(self, labels: Sequence[Label]) -> None:
        for label in labels:
            self._docs.put(f"label:{label.event_id}", "label", label.model_dump(mode="json"))

    def labels(self, run_id: str) -> list[Label]:
        return [Label.model_validate(_drop_id(d)) for d in self._docs.all(run_id, "label")]

    def put_knowledge(self, items: Sequence[Knowledge]) -> None:
        for item in items:
            self._docs.put(item.id, "knowledge", item.model_dump(mode="json"))

    def knowledge(self, run_id: str, persona_id: str | None = None) -> list[Knowledge]:
        items = [Knowledge.model_validate(d) for d in self._docs.all(run_id, "knowledge")]
        return [k for k in items if persona_id in (None, k.persona_id)]


class CosmosLog:
    def __init__(self, container: ContainerProxy) -> None:
        self._docs = _Docs(container)

    def put(self, entry: LogEntry) -> None:
        self._docs.put(entry.id, "log", entry.model_dump(mode="json"))

    def entries(self, run_id: str) -> list[LogEntry]:
        entries = [LOG_ENTRY.validate_python(_drop_id(d)) for d in self._docs.all(run_id, "log")]
        return sorted(entries, key=lambda e: (e.at, e.id))


def _drop_id(doc: dict[str, Any]) -> dict[str, Any]:
    """id を項目に持たないモデル（ラベル、状態、ログ）の文書は、読むときに id を落とす。"""
    return {k: v for k, v in doc.items() if k != "id"}

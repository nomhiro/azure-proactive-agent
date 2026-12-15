"""業務システムの写しの Cosmos DB の store（コンテナーの偽物で etag の振る舞いだけを見る）と、
ingest が出したイベントが events のメッセージを経て Triage に届くまで（設計書 21.16 の 4）。"""

import json
from dataclasses import replace
from datetime import timedelta

import pytest
from azure.cosmos.exceptions import (
    CosmosAccessConditionFailedError,
    CosmosResourceExistsError,
    CosmosResourceNotFoundError,
)
from fastapi.testclient import TestClient

from fakes import NOW, make_harness, real_config
from proactive_agent.ingest_app import ServiceBusEventSender, create_app
from proactive_agent.rules import Assignment
from proactive_agent.sim_auth import PRINCIPAL_ID_HEADER
from proactive_agent.triage_worker import handle_message
from proactive_agent.workplace import CosmosWorkplaceStore, WorkplaceRecord
from test_triage_worker import FakeMessage, FakeReceiver
from test_workplace import JOB, RECORD, body


def record(status: str, minutes: int) -> WorkplaceRecord:
    return WorkplaceRecord(
        id="TR-1",
        workplace="k2-door",
        kind="trouble",
        record={"id": "TR-1", "status": status},
        event_key=f"key-{minutes}",
        event_time=NOW + timedelta(minutes=minutes),
    )


class FakeContainer:
    """create は同じ id で 409、replace は etag が合わなければ 412、なければ 404。"""

    def __init__(self) -> None:
        self.items: dict[str, dict] = {}
        self.n = 0
        self.before_write: list = []  # 読んだあとに、別のレプリカが書いた場面を作る

    def _write(self, body: dict) -> dict:
        self.n += 1
        self.items[body["id"]] = {**body, "_etag": f'"{self.n}"'}
        return self.items[body["id"]]

    def _race(self) -> None:
        if self.before_write:
            self.before_write.pop(0)()

    def read_item(self, item, partition_key):
        assert partition_key == "k2-door"
        if item not in self.items:
            raise CosmosResourceNotFoundError(message="not found")
        return self.items[item]

    def create_item(self, body):
        self._race()
        if body["id"] in self.items:
            raise CosmosResourceExistsError(message="conflict")
        return self._write(body)

    def replace_item(self, item, body, *, etag, match_condition):
        assert "IfNotModified" in str(match_condition)
        self._race()
        if item not in self.items:
            raise CosmosResourceNotFoundError(message="not found")
        if self.items[item]["_etag"] != etag:
            raise CosmosAccessConditionFailedError(message="precondition failed")
        return self._write(body)


def test_the_store_creates_then_replaces_with_a_newer_event_and_ignores_an_older_one():
    container = FakeContainer()
    store = CosmosWorkplaceStore(container)
    assert store.upsert(record("open", 0)) is True
    assert store.upsert(record("closed", 5)) is True
    assert store.upsert(record("open", 0)) is False  # 古い再配信
    assert store.get("k2-door", "TR-1").record["status"] == "closed"
    doc = container.items["TR-1"]
    assert (doc["workplace"], doc["kind"], doc["event_key"]) == ("k2-door", "trouble", "key-5")
    assert store.get("k2-door", "nothing") is None


def test_the_same_event_written_twice_leaves_one_equal_document():
    container = FakeContainer()
    store = CosmosWorkplaceStore(container)
    assert store.upsert(record("open", 0)) and store.upsert(record("open", 0))
    assert list(container.items) == ["TR-1"]
    assert store.get("k2-door", "TR-1").record["status"] == "open"


def test_a_newer_copy_written_by_another_replica_after_the_read_is_not_overwritten():
    container = FakeContainer()
    store = CosmosWorkplaceStore(container)
    store.upsert(record("open", 0))
    # このレプリカが読んだあと、置き換える前に、別のレプリカが新しいイベントの写しを書く
    container.before_write.append(lambda: container._write(record("closed", 9).model_dump()))
    assert store.upsert(record("updated", 3)) is False
    assert container.items["TR-1"]["record"]["status"] == "closed"


def test_two_creates_that_race_both_end_up_with_the_newer_event():
    container = FakeContainer()
    store = CosmosWorkplaceStore(container)
    container.before_write.append(lambda: container._write(record("open", 1).model_dump()))
    assert store.upsert(record("closed", 5)) is True  # 先に作られていたが、こちらのほうが新しい
    assert container.items["TR-1"]["record"]["status"] == "closed"


def test_a_record_that_keeps_losing_the_race_fails_so_the_message_is_redelivered():
    container = FakeContainer()
    store = CosmosWorkplaceStore(container)
    store.upsert(record("open", 0))
    for _ in range(10):
        container.before_write.append(lambda: container._write(record("open", 0).model_dump()))
    with pytest.raises(RuntimeError):
        store.upsert(record("closed", 5))


# ---- 出したイベントが、events のメッセージを経て Triage に届く ----


class QueueSender:
    """ServiceBusEventSender と同じ本文と MessageId で、メッセージを作る。"""

    def __init__(self) -> None:
        self.messages: list[FakeMessage] = []

    def get_queue_sender(self, queue):
        outer = self

        class Sender:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def send_messages(self, message):
                outer.messages.append(
                    FakeMessage(message.message_id, [b"".join(message.body)], sequence_number=1)
                )

        return Sender()


def test_what_ingest_emits_for_a_workplace_event_lands_in_the_record_copy_and_the_inbox():
    h = make_harness()
    mine = Assignment(
        assignment_id="a-k2",
        tenant_id="contoso",
        project_id="k2-door",
        source="workplace",
        workplaces=["k2-door"],
    )
    deps = replace(
        h.deps, config=replace(h.deps.config, assignments=[*h.deps.config.assignments, mine])
    )
    queue = QueueSender()
    app = create_app(
        real_config().sources,
        lambda: b"x",
        ServiceBusEventSender(queue),
        sim_writer_id=JOB,
    )
    response = TestClient(app).post(
        "/workplace",
        content=json.dumps(body()),
        headers={"Content-Type": "application/json", PRINCIPAL_ID_HEADER: JOB},
    )
    assert response.status_code == 202
    (message,) = queue.messages
    assert message.message_id.startswith(response.json()["event_key"] + ".")

    receiver = FakeReceiver()
    handle_message(receiver, message, deps)

    assert receiver.settled == {message.message_id: "complete"}
    assert h.workplace.docs[("k2-door", RECORD["id"])].record == RECORD
    (sent,) = h.inbox.sent
    assert sent.project_id == "k2-door"
    assert "subject: k2-door/TR-0001" in sent.text and RECORD["title"] in sent.text
    assert RECORD["body"] in sent.text

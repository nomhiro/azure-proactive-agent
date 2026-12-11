import json

import pytest
from fastapi.testclient import TestClient

from fakes import NOW, real_config
from proactive_agent.gateway import GatewayEvent, sign
from proactive_agent.ingest_app import (
    KeyVaultSecret,
    SecretUnavailable,
    create_app,
    events_message_id,
)

SECRET = b"unit-test-secret"
PAYLOAD = {
    "action": "opened",
    "issue": {"number": 3, "title": "t", "labels": []},
    "repository": {"full_name": "contoso/checkout-api"},
    "sender": {"login": "me", "type": "User"},
}


class RecordingSender:
    def __init__(self) -> None:
        self.sent: list[GatewayEvent] = []
        self.fail = False

    def send(self, event: GatewayEvent) -> None:
        if self.fail:
            raise RuntimeError("Service Bus に届かない")
        self.sent.append(event)


def make_client(secret=lambda: SECRET) -> tuple[TestClient, RecordingSender]:
    sender = RecordingSender()
    app = create_app(real_config().sources, secret, sender, clock=lambda: NOW)
    return TestClient(app), sender


def post(client: TestClient, payload=PAYLOAD, *, event="issues", delivery="d-1", secret=SECRET):
    body = json.dumps(payload).encode()
    return client.post(
        "/github",
        content=body,
        headers={
            "X-Hub-Signature-256": sign(secret, body),
            "X-GitHub-Event": event,
            "X-GitHub-Delivery": delivery,
            "Content-Type": "application/json",
        },
    )


def test_valid_delivery_is_queued_and_acknowledged_with_202():
    client, sender = make_client()
    response = post(client)
    assert response.status_code == 202
    (event,) = sender.sent
    assert response.json() == {"status": "accepted", "event_key": event.event_key}
    assert event.type == "com.github.issues.opened"


def test_tampered_delivery_is_401_and_never_queued():
    client, sender = make_client()
    response = post(client, secret=b"someone else")
    assert response.status_code == 401
    assert sender.sent == []


def test_the_same_delivery_sent_twice_reaches_the_queue_twice():
    # 重複は Ingest でも Service Bus でも捨てない。Triage が判断ログに dedupe として残す。
    client, sender = make_client()
    assert post(client).status_code == 202
    assert post(client).status_code == 202
    assert len(sender.sent) == 2
    assert sender.sent[0].event_key == sender.sent[1].event_key


def test_ping_is_200_and_not_queued():
    client, sender = make_client()
    response = post(client, {"zen": "x", "hook_id": 1}, event="ping")
    assert response.status_code == 200 and sender.sent == []


def test_unregistered_event_is_422():
    client, sender = make_client()
    response = post(client, {"repository": {"full_name": "a/b"}}, event="star")
    assert response.status_code == 422 and sender.sent == []


def test_missing_secret_rejects_everything_with_503():
    def missing() -> bytes:
        raise SecretUnavailable("kv が読めない")

    client, sender = make_client(missing)
    assert post(client).status_code == 503
    assert sender.sent == []


def test_queue_failure_is_503_so_github_shows_the_delivery_as_failed():
    client, sender = make_client()
    sender.fail = True
    assert post(client).status_code == 503


def test_declared_oversize_body_is_413_without_reading_it():
    client, sender = make_client()
    response = client.post("/github", content=b"x" * 300_000)
    assert response.status_code == 413 and sender.sent == []


def test_healthz():
    client, _ = make_client()
    assert client.get("/healthz").json() == {"status": "ok"}


class FakeSecretClient:
    def __init__(self, values: list[str | None | Exception]) -> None:
        self.values = values
        self.calls = 0

    def get_secret(self, name: str):
        value = self.values[min(self.calls, len(self.values) - 1)]
        self.calls += 1
        if isinstance(value, Exception):
            raise value
        return type("S", (), {"value": value})()


def test_secret_is_cached_and_empty_or_failed_reads_are_not_remembered():
    client = FakeSecretClient(["abc"])
    secret = KeyVaultSecret(client, "n", ttl_seconds=60)
    assert secret() == b"abc" and secret() == b"abc"
    assert client.calls == 1

    empty = KeyVaultSecret(FakeSecretClient([""]), "n")
    with pytest.raises(SecretUnavailable):
        empty()
    broken = KeyVaultSecret(FakeSecretClient([RuntimeError("403")]), "n")
    with pytest.raises(SecretUnavailable):
        broken()


def test_events_message_id_starts_with_the_event_key_and_differs_each_time():
    a, b = events_message_id("k" * 32), events_message_id("k" * 32)
    assert a.startswith("k" * 32 + ".") and b.startswith("k" * 32 + ".") and a != b
    assert len(a) <= 128  # Service Bus の MessageId の上限

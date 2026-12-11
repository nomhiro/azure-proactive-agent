"""dispatcher の振る舞い（17章）。一時的な失敗は再試行で届き、sent の行は飛ばし、配信の直後に
落ちても、チャットのメッセージは1件のまま。"""

import json

import pytest

from fakes import NOW
from fakes_outbox import FakeChat, FakeMessage, FakeOutbox, FakeReceiver
from proactive_agent.dispatcher import (
    ChatAdapter,
    DeliveryContext,
    DispatcherDeps,
    FaultInjectingAdapter,
    Faults,
    PermanentDeliveryError,
    TransientDeliveryError,
    handle_message,
    parse_faults,
)
from proactive_agent.outbox import OutboxMessage

PROJECT = "demo"


class Crash(BaseException):
    """プロセスが落ちたことの代わり（本番は os._exit）。"""


def row(seq: int = 1, **changes) -> OutboxMessage:
    return OutboxMessage(
        id=f"run1-{seq:02d}",
        tenant_id="contoso",
        project_id=PROJECT,
        run_id="run1",
        seq=seq,
        channel="chat",
        thread_key="ci-main",
        text="CI が落ちた",
        created_at=NOW,
        **changes,
    )


def request(message_id: str, delivery_count: int = 0) -> FakeMessage:
    body = json.dumps({"project_id": PROJECT, "message_id": message_id}).encode()
    return FakeMessage(message_id, [body], delivery_count)


class Rig:
    def __init__(self, faults: Faults | None = None, adapter=None, max_attempts: int = 5) -> None:
        self.outbox = FakeOutbox()
        self.chat = FakeChat()
        self.sleeps: list[float] = []
        adapter = adapter or ChatAdapter(self.chat, clock=lambda: NOW)
        if faults:

            def crash() -> None:
                raise Crash

            adapter = FaultInjectingAdapter(adapter, faults, crash=crash)
        self.deps = DispatcherDeps(
            outbox=self.outbox,
            adapters={"chat": adapter},
            clock=lambda: NOW,
            sleep=self.sleeps.append,
            jitter=lambda delay: delay,
            max_attempts=max_attempts,
        )

    def add(self, **changes) -> OutboxMessage:
        message = row(**changes)
        self.outbox.rows[(message.project_id, message.id)] = message
        return message

    def handle(self, message: FakeMessage) -> tuple[str, FakeReceiver]:
        receiver = FakeReceiver()
        result = handle_message(receiver, message, self.deps, PROJECT)
        return result, receiver


def test_pending_row_is_posted_to_the_chat_and_marked_sent():
    rig = Rig()
    message = rig.add()
    result, receiver = rig.handle(request(message.id))

    assert result == "completed" and receiver.settled == {message.id: "complete"}
    stored = rig.outbox.get(PROJECT, message.id)
    assert (stored.status, stored.attempts, stored.sent_at) == ("sent", 1, NOW)
    (chat_message,) = rig.chat.in_thread(PROJECT, "ci-main")
    assert chat_message.id == message.id and chat_message.author.kind == "agent"
    assert chat_message.run_id == "run1"


def test_followup_to_the_same_thread_key_lands_in_the_same_thread():
    rig = Rig()
    first, second = rig.add(seq=1), rig.add(seq=2)
    rig.handle(request(first.id))
    rig.handle(request(second.id))
    assert len(rig.chat.threads) == 1
    assert [m.id for m in rig.chat.in_thread(PROJECT, "ci-main")] == [first.id, second.id]


def test_row_that_is_already_sent_is_skipped():
    rig = Rig()
    message = rig.add(status="sent", attempts=1, sent_at=NOW)
    result, receiver = rig.handle(request(message.id))
    assert result == "completed" and receiver.settled == {message.id: "complete"}
    assert rig.chat.messages == {}  # アダプターを呼ばない
    assert rig.outbox.get(PROJECT, message.id).attempts == 1


@pytest.mark.parametrize("n", [1, 2, 3])
def test_transient_failures_are_retried_with_retry_after_and_end_sent(n: int):
    rig = Rig(Faults(transient=n))
    message = rig.add()
    result, receiver = rig.handle(request(message.id))

    assert result == "completed" and receiver.settled == {message.id: "complete"}
    stored = rig.outbox.get(PROJECT, message.id)
    assert (stored.status, stored.attempts, stored.last_error) == ("sent", n + 1, None)
    assert rig.sleeps == [1.0] * n  # 注入した Retry-After 1 秒のとおりに待った
    assert len(rig.chat.in_thread(PROJECT, "ci-main")) == 1


def test_exhausted_retries_abandon_and_the_redelivery_finishes_the_job():
    rig = Rig(Faults(transient=4), max_attempts=3)
    message = rig.add()

    result, receiver = rig.handle(request(message.id))
    stored = rig.outbox.get(PROJECT, message.id)
    assert result == "abandoned" and receiver.settled == {message.id: "abandon"}
    assert (stored.status, stored.attempts) == ("pending", 3)
    assert "429 相当" in stored.last_error and rig.chat.messages == {}

    result, receiver = rig.handle(request(message.id, delivery_count=1))
    stored = rig.outbox.get(PROJECT, message.id)
    assert result == "completed" and (stored.status, stored.attempts) == ("sent", 5)
    assert len(rig.chat.in_thread(PROJECT, "ci-main")) == 1


class Flaky:
    def __init__(self, errors: list[Exception]) -> None:
        self.errors = errors
        self.delivered = 0

    def deliver(self, message: OutboxMessage, ctx: DeliveryContext) -> str:
        if self.errors:
            raise self.errors.pop(0)
        self.delivered += 1
        return "delivered"


def test_backoff_without_retry_after_doubles_each_time():
    flaky = Flaky([TransientDeliveryError("503")] * 3)
    rig = Rig(adapter=flaky)
    message = rig.add()
    result, _ = rig.handle(request(message.id))
    assert result == "completed" and flaky.delivered == 1
    assert rig.sleeps == [1.0, 2.0, 4.0]


def test_unexpected_error_is_treated_as_transient():
    flaky = Flaky([ConnectionError("reset")])
    rig = Rig(adapter=flaky)
    message = rig.add()
    result, _ = rig.handle(request(message.id))
    assert result == "completed" and rig.outbox.get(PROJECT, message.id).attempts == 2


def test_retry_after_longer_than_the_cap_abandons_instead_of_waiting():
    rig = Rig(adapter=Flaky([TransientDeliveryError("429", retry_after=600)]))
    message = rig.add()
    result, receiver = rig.handle(request(message.id))
    assert result == "abandoned" and receiver.settled == {message.id: "abandon"}
    assert 600 not in rig.sleeps


def test_permanent_failure_marks_the_row_failed_and_dead_letters_without_retry():
    flaky = Flaky([PermanentDeliveryError("チャネルがない")])
    rig = Rig(adapter=flaky)
    message = rig.add()
    result, receiver = rig.handle(request(message.id))

    stored = rig.outbox.get(PROJECT, message.id)
    assert result == "dead_lettered"
    assert receiver.settled == {message.id: "dead-letter:PermanentDeliveryError"}
    assert (stored.status, stored.attempts, stored.last_error) == ("failed", 1, "チャネルがない")


def test_crash_after_deliver_then_redelivery_leaves_one_chat_message():
    rig = Rig(Faults(crash_after_deliver=True))
    message = rig.add()

    with pytest.raises(Crash):
        rig.handle(request(message.id, delivery_count=0))
    crashed = rig.outbox.get(PROJECT, message.id)
    assert (crashed.status, crashed.attempts) == ("pending", 1)  # sent は書けていない
    assert len(rig.chat.in_thread(PROJECT, "ci-main")) == 1  # 配信はされていた

    # 落ちて接続が切れると、メッセージは解放されて直ちに戻る。delivery_count は増えない
    result, receiver = rig.handle(request(message.id, delivery_count=0))

    stored = rig.outbox.get(PROJECT, message.id)
    assert result == "completed" and receiver.settled == {message.id: "complete"}
    assert (stored.status, stored.attempts) == ("sent", 2)
    assert len(rig.chat.in_thread(PROJECT, "ci-main")) == 1


def test_redelivery_of_a_delivered_message_takes_the_already_exists_path(
    caplog: pytest.LogCaptureFixture,
):
    rig = Rig(Faults(crash_after_deliver=True))
    message = rig.add()
    with pytest.raises(Crash):
        rig.handle(request(message.id))
    with caplog.at_level("INFO"):
        rig.handle(request(message.id, delivery_count=0))
    assert any("すでにある（conflict）" in r.message for r in caplog.records)


def test_crash_fault_fires_only_on_the_first_attempt_whatever_the_delivery_count():
    rig = Rig(Faults(crash_after_deliver=True))
    message = rig.add()
    rig.outbox.begin_attempt(message)  # 前のプロセスが1回試して落ちた（行の attempts が 1）
    result, _ = rig.handle(request(message.id, delivery_count=0))
    assert result == "completed"


def test_crash_fault_waits_for_the_transient_failures_to_run_out():
    rig = Rig(Faults(transient=1, crash_after_deliver=True))
    message = rig.add()
    with pytest.raises(Crash):
        rig.handle(request(message.id))
    crashed = rig.outbox.get(PROJECT, message.id)
    assert crashed.attempts == 2  # 1回目は注入した一時的な失敗、2回目で配信して落ちた
    assert len(rig.chat.in_thread(PROJECT, "ci-main")) == 1


def test_missing_row_and_unreadable_request_are_dead_lettered():
    rig = Rig()
    result, receiver = rig.handle(request("nope-01"))
    assert result == "dead_lettered" and receiver.settled == {
        "nope-01": "dead-letter:OutboxRowMissing"
    }

    bad = FakeMessage("bad", [b"not json"])
    result, receiver = rig.handle(bad)
    assert result == "dead_lettered" and receiver.settled == {"bad": "dead-letter:PoisonMessage"}


def test_request_for_another_project_is_dead_lettered():
    rig = Rig()
    body = json.dumps({"project_id": "other", "message_id": "x"}).encode()
    result, _ = rig.handle(FakeMessage("x", [body]))
    assert result == "dead_lettered"


def test_fault_spec_parsing():
    assert parse_faults(None) == Faults() and not parse_faults("").enabled
    assert parse_faults("transient=2") == Faults(transient=2)
    assert parse_faults("crash_after_deliver=1") == Faults(crash_after_deliver=True)
    both = parse_faults("transient=2, crash_after_deliver=1")
    assert both.enabled and both.transient == 2 and both.crash_after_deliver
    for bad in ("transient", "transient=x", "boom=1"):
        with pytest.raises(ValueError):
            parse_faults(bad)

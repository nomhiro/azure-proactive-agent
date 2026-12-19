import json
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from fakes_outbox import FakeChat
from proactive_agent.chat import (
    AGENT_AUTHOR,
    is_valid_thread_key,
    thread_id_for,
    title_of,
)
from proactive_agent.events import InboxEvent
from proactive_agent.tools import MAX_POSTS_PER_RUN
from test_tools import make_context, run

MEMBER = {
    "event_id": "e1",
    "tenant_id": "contoso",
    "project_id": "demo",
    "kind": "member_message",
    "source": "chat",
    "received_at": "2026-12-12T01:00:00Z",
    "actor_id": "oid-1",
    "text": "状況を教えて",
    "thread_key": "m-1a2b3c",
}


# ---- スレッドの ID と key ----


def test_thread_id_is_the_same_for_the_same_project_and_key():
    assert thread_id_for("demo", "ci-main") == thread_id_for("demo", "ci-main")


def test_thread_id_differs_by_project_and_by_key():
    ids = {thread_id_for("a", "k"), thread_id_for("b", "k"), thread_id_for("a", "j")}
    assert len(ids) == 3


@pytest.mark.parametrize("key", ["ci-main", "m-0a1b2c3d", "x", "0", "a" * 64])
def test_valid_keys(key: str):
    assert is_valid_thread_key(key)


@pytest.mark.parametrize("key", ["", "Ci", "-x", "x_y", "x" * 65, "x\n", "あ", "a.b", "a/b"])
def test_invalid_keys(key: str):
    assert not is_valid_thread_key(key)


def test_title_is_the_first_nonempty_line_cut_short():
    assert title_of("\n  CI が落ちた \n詳細") == "CI が落ちた"
    assert len(title_of("あ" * 200)) == 80


# ---- InboxEvent の thread_key ----


def test_member_message_needs_actor_text_and_thread_key():
    assert InboxEvent.model_validate(MEMBER).thread_key == "m-1a2b3c"
    for missing in ("actor_id", "text", "thread_key"):
        with pytest.raises(ValidationError):
            InboxEvent.model_validate({k: v for k, v in MEMBER.items() if k != missing})


@pytest.mark.parametrize("key", ["", "-a", "A", "a_b", "a b", "あ", "a" * 65, "ci/main"])
def test_malformed_thread_key_is_rejected_on_the_event(key: str):
    with pytest.raises(ValidationError):
        InboxEvent.model_validate({**MEMBER, "thread_key": key})


# ---- ツール post_message と list_threads ----


def test_post_message_is_buffered_not_delivered():
    ctx = make_context()
    result = run("post_message", {"thread_key": "ci-main", "text": " CI が落ちた "}, ctx)
    assert not result.startswith("Error:")
    assert [(p.thread_key, p.text) for p in ctx.posts.posts] == [("ci-main", "CI が落ちた")]


@pytest.mark.parametrize("key", ["", "Bad Key", "x" * 65, "-x"])
def test_post_message_rejects_a_malformed_key_and_buffers_nothing(key: str):
    ctx = make_context()
    assert run("post_message", {"thread_key": key, "text": "t"}, ctx).startswith("Error:")
    assert ctx.posts.posts == []


def test_post_message_rejects_empty_text():
    ctx = make_context()
    assert run("post_message", {"thread_key": "k", "text": "  "}, ctx).startswith("Error:")


def test_eleventh_post_in_a_run_is_refused():
    ctx = make_context()
    for i in range(MAX_POSTS_PER_RUN):
        reply = run("post_message", {"thread_key": f"k{i}", "text": "t"}, ctx)
        assert not reply.startswith("Error:")
    assert run("post_message", {"thread_key": "k", "text": "t"}, ctx).startswith("Error:")
    assert len(ctx.posts.posts) == MAX_POSTS_PER_RUN


def _post(chat: FakeChat, project: str, key: str, minute: int, text: str) -> None:
    chat.add_message(
        project,
        key,
        message_id=f"{project}-{key}-{minute}",
        author=AGENT_AUTHOR,
        text=text,
        at=datetime(2026, 12, 12, 1, minute, tzinfo=UTC),
    )


def test_list_threads_returns_keys_newest_first():
    chat = FakeChat()
    _post(chat, "demo", "old-topic", 0, "old-topic の件")
    _post(chat, "demo", "new-topic", 1, "new-topic の件")
    found = json.loads(run("list_threads", {}, make_context(chat=chat)))
    assert [t["key"] for t in found] == ["new-topic", "old-topic"]
    assert found[0]["title"] == "new-topic の件"


def test_list_threads_only_shows_the_current_project():
    chat = FakeChat()
    _post(chat, "other", "secret", 0, "t")
    assert json.loads(run("list_threads", {}, make_context(chat=chat))) == []


def test_read_thread_returns_the_messages_oldest_first_with_their_ids():
    chat = FakeChat()
    _post(chat, "demo", "topic", 0, "最初の質問")
    _post(chat, "demo", "topic", 1, "返事")
    _post(chat, "demo", "other-topic", 2, "別の話")
    found = json.loads(run("read_thread", {"thread_key": "topic"}, make_context(chat=chat)))
    assert [(m["id"], m["text"]) for m in found] == [
        ("demo-topic-0", "最初の質問"),
        ("demo-topic-1", "返事"),
    ]
    assert found[0]["author_kind"] == "agent"


def test_read_thread_does_not_read_another_projects_thread():
    chat = FakeChat()
    _post(chat, "other", "topic", 0, "t")
    assert run("read_thread", {"thread_key": "topic"}, make_context(chat=chat)).startswith("Error:")


@pytest.mark.parametrize("key", ["", "Bad Key", "-x"])
def test_read_thread_rejects_a_malformed_key(key: str):
    assert run("read_thread", {"thread_key": key}, make_context()).startswith("Error:")


def test_list_threads_rejects_a_bad_limit():
    assert run("list_threads", {"limit": 0}, make_context()).startswith("Error:")
    assert run("list_threads", {"limit": "5"}, make_context()).startswith("Error:")
